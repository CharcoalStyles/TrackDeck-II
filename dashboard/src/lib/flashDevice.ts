import type { components } from '../api/schema'

type FirmwareInfo = components['schemas']['FirmwareInfo']

// The ESP32-S3's built-in USB port.
const ESPRESSIF_USB_VENDOR_ID = 0x303a

/** Why this browser can't flash, or null if it can. */
export function flashingUnavailable(): string | null {
  if (!window.isSecureContext) {
    return 'Browsers only allow USB access over HTTPS or on localhost. Open the dashboard at its https:// address, or flash from local dev.'
  }
  if (!('serial' in navigator)) return 'This browser can’t reach USB devices. Use Chrome or Edge on a computer.'
  return null
}

async function download(path: string): Promise<Uint8Array> {
  const response = await fetch(path)
  if (!response.ok) throw new Error(`Couldn’t download ${path} (${response.status}).`)
  return new Uint8Array(await response.arrayBuffer())
}

/**
 * Write the firmware and the saved device settings over USB. Call it straight
 * from a click: the browser only shows its port picker in response to one.
 * Leaves the rest of the flash alone, so nothing else on the device is lost.
 */
export async function flashDevice(info: FirmwareInfo, onProgress: (message: string) => void): Promise<void> {
  if (info.config_offset == null) throw new Error('No firmware has been built.')
  const port = await navigator.serial
    .requestPort({ filters: [{ usbVendorId: ESPRESSIF_USB_VENDOR_ID }] })
    .catch((error: unknown) => {
      // What the browser throws when its picker is closed without a choice.
      if (error instanceof DOMException && error.name === 'NotFoundError') throw new Error('No device was picked.')
      throw error
    })

  onProgress('Downloading the firmware…')
  const [{ ESPLoader, Transport }, { md5 }, ...data] = await Promise.all([
    // Only loaded here: most visits never flash anything.
    import('esptool-js'),
    import('js-md5'),
    ...info.parts.map((part) => download(`/admin/firmware/parts/${encodeURIComponent(part.name)}`)),
    download('/admin/firmware/config.bin'),
  ])
  const offsets = [...info.parts.map((part) => part.offset), info.config_offset]
  const fileArray = data.map((bytes, i) => ({ data: bytes, address: offsets[i] }))
  const totalBytes = data.reduce((sum, bytes) => sum + bytes.length, 0)

  const transport = new Transport(port)
  try {
    onProgress('Connecting to the device…')
    const loader = new ESPLoader({ transport, baudrate: 115200, romBaudrate: 115200 })
    await loader.main()
    const chip = loader.chip.CHIP_NAME
    if (chip !== 'ESP32-S3') throw new Error(`This is an ${chip}, not the TrackDeck device.`)

    await loader.writeFlash({
      fileArray,
      // The build already set these in the bootloader's header.
      flashMode: 'keep',
      flashFreq: 'keep',
      flashSize: 'keep',
      eraseAll: false,
      compress: true,
      // Makes the loader check what landed in flash against what was sent.
      calculateMD5Hash: (image) => md5(image),
      reportProgress: (index, written, total) => {
        const before = data.slice(0, index).reduce((sum, bytes) => sum + bytes.length, 0)
        const done = before + (written / total) * data[index].length
        onProgress(`Writing… ${Math.floor((100 * done) / totalBytes)}%`)
      },
    })
    // Everything is written and checked by now, and this board usually needs a
    // replug to restart anyway, so a failed reset isn't a failed flash.
    await loader.after('hard_reset').catch(() => {})
  } finally {
    // The device may already be gone; that mustn't hide the real error.
    await transport.disconnect().catch(() => {})
  }
}
