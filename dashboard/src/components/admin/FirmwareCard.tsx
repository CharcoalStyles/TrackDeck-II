import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { components } from '../../api/schema'
import { flashDevice, flashingUnavailable } from '../../lib/flashDevice'
import Card from '../Card'

type FirmwareInfo = components['schemas']['FirmwareInfo']

const inputClass =
  'w-full min-w-0 rounded border border-border bg-card-alt px-3 py-2 text-sm text-text-primary outline-none focus:border-accent'
const primaryBtn =
  'rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white hover:bg-accent-hover disabled:opacity-50'
const smallBtn =
  'shrink-0 rounded-lg border border-border bg-card-alt px-3 py-2 text-sm hover:border-accent disabled:opacity-50'

// FastAPI sends its own validation errors as a list and ours as a string.
function errorText(error: unknown, fallback: string): string {
  const detail = (error as { detail?: unknown }).detail
  if (typeof detail === 'string') return detail
  const first = Array.isArray(detail) ? (detail[0] as { msg?: string }) : undefined
  return first?.msg?.replace(/^Value error, /, '') ?? fallback
}

export default function FirmwareCard() {
  const infoQuery = useQuery({
    queryKey: ['firmware'],
    queryFn: async () => {
      const { data, error } = await api.GET('/admin/firmware')
      if (error || !data) throw new Error('Could not load the firmware details.')
      return data
    },
    // A refetch on focus would come back mid-flash or mid-edit.
    refetchOnWindowFocus: false,
  })
  const info = infoQuery.data
  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Device firmware</h2>
      {infoQuery.isPending && <p className="text-sm text-text-muted">Loading…</p>}
      {infoQuery.error && <p className="text-sm text-danger">{infoQuery.error.message}</p>}
      {info && (
        <>
          <Flasher info={info} />
          {info.can_download && <DownloadBuild hasBuild={info.version != null} />}
          <DeviceSettings info={info} />
        </>
      )}
    </Card>
  )
}

function Flasher({ info }: { info: FirmwareInfo }) {
  const [progress, setProgress] = useState('')
  const flash = useMutation({ mutationFn: () => flashDevice(info, setProgress) })

  if (!info.version) {
    return (
      <p className="text-sm text-text-muted">
        There’s no firmware here to flash yet.
      </p>
    )
  }
  const unavailable = flashingUnavailable()
  const configured = info.networks.length > 0
  return (
    <>
      <p className="mb-3 text-sm text-text-muted">
        Version {info.version} is ready to install over USB, along with the saved settings below.
      </p>
      {unavailable ? (
        <p className="text-sm text-danger">{unavailable}</p>
      ) : (
        <>
          <ol className="mb-3 list-decimal pl-5 text-sm">
            <li>Unplug the device. Hold its BOOT button while you plug it into this computer, then let go.</li>
            <li>Press Flash and pick the device from the browser’s list.</li>
            <li>When it’s done, unplug it and plug it back in.</li>
          </ol>
          <button
            type="button"
            onClick={() => flash.mutate()}
            disabled={flash.isPending || !configured}
            className={primaryBtn}
          >
            {flash.isPending ? 'Flashing…' : 'Flash'}
          </button>
          {!configured && <p className="mt-2 text-sm text-text-muted">Save the settings below first.</p>}
          <div role="status" className="mt-2 text-sm">
            {flash.isPending && <p className="text-text-muted">{progress} Keep the device plugged in.</p>}
            {flash.isSuccess && (
              <p className="text-accent">Done. Unplug the device and plug it back in to start {info.version}.</p>
            )}
            {flash.isError && (
              <p className="break-words text-danger">
                {flash.error.message.replace(/[.!]?$/, '.')} Repeat step 1 and try again.
              </p>
            )}
          </div>
        </>
      )}
    </>
  )
}

// Local dev only: the Docker image comes with its own build.
function DownloadBuild({ hasBuild }: { hasBuild: boolean }) {
  const queryClient = useQueryClient()
  const download = useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST('/admin/firmware/download')
      if (error || !data) throw new Error(errorText(error, 'Could not download the firmware.'))
      queryClient.setQueryData(['firmware'], data)
      return data
    },
  })
  return (
    <div className="mt-3 text-sm">
      <button type="button" onClick={() => download.mutate()} disabled={download.isPending} className={smallBtn}>
        {download.isPending ? 'Downloading…' : hasBuild ? 'Get the latest build' : 'Download the firmware'}
      </button>
      <div role="status" className="mt-2">
        {download.isSuccess && <p className="text-accent">Downloaded {download.data.version} from GitHub.</p>}
        {download.isError && <p className="break-words text-danger">{download.error.message}</p>}
      </div>
    </div>
  )
}

interface NetworkRow {
  key: number
  ssid: string
  password: string
}

let nextKey = 0
const newRow = (ssid = ''): NetworkRow => ({ key: nextKey++, ssid, password: '' })

function DeviceSettings({ info }: { info: FirmwareInfo }) {
  const queryClient = useQueryClient()
  const [backendUrl, setBackendUrl] = useState(info.backend_url)
  const [networks, setNetworks] = useState(() =>
    info.networks.length ? info.networks.map((n) => newRow(n.ssid)) : [newRow()],
  )
  const [otherToken, setOtherToken] = useState(info.custom_token_set)
  const [token, setToken] = useState('')
  const savedSsids = new Set(info.networks.map((n) => n.ssid))

  const save = useMutation({
    mutationFn: async () => {
      if (otherToken && !token && !info.custom_token_set) throw new Error('Paste the other server’s token.')
      const { data, error } = await api.PUT('/admin/firmware/settings', {
        body: {
          backend_url: backendUrl,
          // null keeps the saved token; '' goes back to this server's own.
          api_token: otherToken ? token || null : '',
          networks: networks.map((n) => ({ ssid: n.ssid, password: n.password || null })),
        },
      })
      if (error || !data) throw new Error(errorText(error, 'Could not save the settings.'))
      queryClient.setQueryData(['firmware'], data)
      setBackendUrl(data.backend_url)
      setToken('')
      setNetworks((rows) => rows.map((row) => ({ ...row, password: '' })))
      const check = await api.POST('/admin/firmware/check')
      return check.data ?? { ok: false, message: 'Could not check the server.' }
    },
  })

  const setRow = (key: number, change: Partial<NetworkRow>) =>
    setNetworks((rows) => rows.map((row) => (row.key === key ? { ...row, ...change } : row)))

  return (
    <form
      className="mt-5 border-t border-border pt-4"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate()
      }}
    >
      <h3 className="font-semibold">Device settings</h3>
      <p className="mb-3 text-sm text-text-muted">Written to the device each time you flash it.</p>

      <label className="mb-3 flex flex-col gap-1 text-sm text-text-muted">
        Server address
        <input
          type="url"
          required
          value={backendUrl}
          onChange={(e) => setBackendUrl(e.target.value)}
          placeholder="e.g. https://assistant.example.com"
          className={inputClass}
        />
      </label>

      <label className="mb-2 flex items-center gap-2 text-sm">
        <input type="checkbox" checked={otherToken} onChange={(e) => setOtherToken(e.target.checked)} />
        That’s a different server from this one
      </label>
      {otherToken && (
        <label className="mb-3 flex flex-col gap-1 text-sm text-text-muted">
          Its device token (API_TOKEN in that server’s .env file)
          <input
            type="password"
            autoComplete="off"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder={info.custom_token_set ? 'Saved — leave blank to keep' : ''}
            className={inputClass}
          />
        </label>
      )}

      <p className="mt-3 mb-1 text-sm text-text-muted">Wi-Fi networks (it joins the strongest one it can see)</p>
      {networks.map((row) => (
        <div key={row.key} className="mb-2 flex gap-2">
          <input
            required
            aria-label="Wi-Fi name"
            placeholder="Name"
            value={row.ssid}
            onChange={(e) => setRow(row.key, { ssid: e.target.value })}
            className={inputClass}
          />
          <input
            type="password"
            autoComplete="off"
            aria-label="Wi-Fi password"
            placeholder={savedSsids.has(row.ssid) ? 'Saved' : 'Password'}
            value={row.password}
            onChange={(e) => setRow(row.key, { password: e.target.value })}
            className={inputClass}
          />
          <button
            type="button"
            onClick={() => setNetworks((rows) => rows.filter((r) => r.key !== row.key))}
            disabled={networks.length === 1}
            aria-label={`Remove ${row.ssid || 'network'}`}
            className={smallBtn}
          >
            Remove
          </button>
        </div>
      ))}
      <div className="mt-3 flex gap-2">
        <button type="submit" disabled={save.isPending} className={primaryBtn}>
          {save.isPending ? 'Saving…' : 'Save settings'}
        </button>
        <button type="button" onClick={() => setNetworks((rows) => [...rows, newRow()])} className={smallBtn}>
          Add network
        </button>
      </div>
      <div role="status" className="mt-2 text-sm">
        {save.isError && <p className="break-words text-danger">{save.error.message}</p>}
        {save.data && (
          <p className={`break-words ${save.data.ok ? 'text-accent' : 'text-danger'}`}>Saved. {save.data.message}</p>
        )}
      </div>
    </form>
  )
}
