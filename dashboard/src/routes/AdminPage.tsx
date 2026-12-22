import type { ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import type { components } from '../api/schema'
import Card from '../components/Card'
import FirmwareCard from '../components/admin/FirmwareCard'

type JobInfo = components['schemas']['JobInfo']
type DeviceState = components['schemas']['DeviceState']
type DeviceError = components['schemas']['DeviceError']
type WriterLogEntry = components['schemas']['WriterLogEntry']

const smallBtn =
  'shrink-0 rounded-lg border border-border bg-card-alt px-3 py-2 text-sm hover:border-accent disabled:opacity-50'

function formatTime(epochSeconds: number) {
  return new Date(epochSeconds * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })
}

function ago(epochSeconds: number) {
  const minutes = Math.max(0, Math.round((Date.now() / 1000 - epochSeconds) / 60))
  if (minutes < 1) return 'just now'
  if (minutes < 60) return `${minutes} min ago`
  const hours = Math.floor(minutes / 60)
  return hours < 48 ? `${hours} h ${minutes % 60} min ago` : `${Math.floor(hours / 24)} days ago`
}

const joined = (parts: (string | null | false)[]) => parts.filter(Boolean).join(' · ')

export default function AdminPage() {
  return (
    <div className="grid w-full grid-cols-1 content-start items-start gap-4 lg:grid-cols-2">
      <div className="flex min-w-0 flex-col gap-4">
        <JobsCard />
        <FirmwareCard />
      </div>
      <div className="flex min-w-0 flex-col gap-4">
        <DeviceCard />
        <ErrorsCard />
        <WriterLogCard />
      </div>
    </div>
  )
}

function JobsCard() {
  const jobsQuery = useQuery({
    queryKey: ['admin', 'jobs'],
    queryFn: async () => {
      const { data, error } = await api.GET('/admin/jobs')
      if (error || !data) throw new Error('Could not load the jobs.')
      return data
    },
  })
  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Run now</h2>
      <p className="mb-2 text-sm text-text-muted">Each one does the real thing, including any push or email.</p>
      <LoadState query={jobsQuery} />
      <ul>
        {(jobsQuery.data ?? []).map((job) => (
          <JobRow key={job.id} job={job} />
        ))}
      </ul>
    </Card>
  )
}

function JobRow({ job }: { job: JobInfo }) {
  const queryClient = useQueryClient()
  const run = useMutation({
    mutationFn: async () => {
      const { error } = await api.POST('/admin/jobs/{job_id}', { params: { path: { job_id: job.id } } })
      if (error) {
        const detail = (error as { detail?: unknown }).detail
        throw new Error(typeof detail === 'string' ? detail : 'Failed. Check the server logs.')
      }
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['admin'] }),
  })
  return (
    <li className="flex items-center justify-between gap-3 border-b border-border py-2 last:border-b-0">
      <div className="min-w-0">
        <p className="text-sm font-semibold">{job.title}</p>
        <p className="text-xs text-text-muted">{job.description}</p>
        {run.isSuccess && <p className="text-xs text-accent">Done.</p>}
        {run.isError && <p className="break-words text-xs text-danger">{run.error.message}</p>}
      </div>
      <button
        type="button"
        onClick={() => run.mutate()}
        disabled={run.isPending}
        aria-label={`Run ${job.title}`}
        className={smallBtn}
      >
        {run.isPending ? 'Running…' : 'Run'}
      </button>
    </li>
  )
}

function DeviceCard() {
  const deviceQuery = useQuery({
    queryKey: ['admin', 'device'],
    queryFn: async () => {
      const { data, error } = await api.GET('/admin/device')
      if (error) throw new Error('Could not load the device status.')
      return data ?? null
    },
    refetchInterval: 60_000,
  })
  return (
    <Card>
      <h2 className="mb-2 text-lg font-semibold">Device</h2>
      <LoadState query={deviceQuery} />
      {deviceQuery.data === null && <p className="text-sm text-text-muted">It hasn’t synced yet.</p>}
      {deviceQuery.data && <DeviceFacts state={deviceQuery.data} />}
    </Card>
  )
}

function DeviceFacts({ state }: { state: DeviceState }) {
  const facts: [string, ReactNode][] = [
    ['Last sync', `${ago(state.last_synced_at)} (${formatTime(state.last_synced_at)})`],
    ['Battery', state.battery_mv != null && `${(state.battery_mv / 1000).toFixed(2)} V`],
    ['Wi-Fi signal', state.rssi_dbm != null && `${state.rssi_dbm} dBm`],
    ['Firmware', state.firmware_version],
    ['Woke because', state.wake_reason],
    ['Last reset', state.reset_reason],
    ['Awake for', state.time_awake_ms != null && `${(state.time_awake_ms / 1000).toFixed(1)} s`],
  ]
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
      {facts.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-text-muted">{label}</dt>
          <dd className="min-w-0 break-words">{value || '—'}</dd>
        </div>
      ))}
    </dl>
  )
}

function ErrorsCard() {
  const errorsQuery = useQuery({
    queryKey: ['admin', 'device-errors'],
    queryFn: async () => {
      const { data, error } = await api.GET('/admin/device-errors')
      if (error || !data) throw new Error('Could not load the device errors.')
      return data
    },
  })
  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Recent device errors</h2>
      <LoadState query={errorsQuery} />
      {errorsQuery.data?.length === 0 && <p className="text-sm text-text-muted">None reported.</p>}
      <ul className="max-h-96 overflow-y-auto">
        {(errorsQuery.data ?? []).map((e) => (
          <ErrorRow key={e.id} error={e} />
        ))}
      </ul>
    </Card>
  )
}

function ErrorRow({ error }: { error: DeviceError }) {
  return (
    <li className="border-b border-border py-2 text-sm last:border-b-0">
      <p>
        <span className="font-semibold">{error.error_type}</span>{' '}
        <span className="text-xs text-text-muted">
          {formatTime(error.created_at)}
          {!error.alerted && ' · repeat, no push sent'}
        </span>
      </p>
      {error.message && <p className="break-words">{error.message}</p>}
      <p className="text-xs text-text-muted">
        {joined([
          error.firmware_version && `firmware ${error.firmware_version}`,
          error.wake_reason && `wake ${error.wake_reason}`,
          error.reset_reason && `reset ${error.reset_reason}`,
          error.battery_pct != null
            ? `battery ${error.battery_pct}%`
            : error.battery_mv != null && `battery ${(error.battery_mv / 1000).toFixed(2)} V`,
          error.rssi_dbm != null && `${error.rssi_dbm} dBm`,
          error.free_internal_heap_bytes != null && `${error.free_internal_heap_bytes} B free`,
        ])}
      </p>
    </li>
  )
}

function WriterLogCard() {
  const logQuery = useQuery({
    queryKey: ['admin', 'writer-log'],
    queryFn: async () => {
      const { data, error } = await api.GET('/admin/writer-log')
      if (error || !data) throw new Error('Could not load the writer log.')
      return data
    },
  })
  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Writer log</h2>
      <p className="mb-2 text-sm text-text-muted">Which model wrote each recent reply, and why.</p>
      <LoadState query={logQuery} />
      {logQuery.data?.length === 0 && <p className="text-sm text-text-muted">Nothing written yet.</p>}
      <div className="max-h-128 overflow-y-auto">
        {(logQuery.data ?? []).map((entry, i) => (
          <WriterLogRow key={`${entry.ts}-${i}`} entry={entry} />
        ))}
      </div>
    </Card>
  )
}

function WriterLogRow({ entry }: { entry: WriterLogEntry }) {
  return (
    <details className="border-b border-border py-2 text-sm last:border-b-0">
      <summary className="cursor-pointer">
        <span className="font-semibold">{entry.route}</span>{' '}
        <span className="text-xs text-text-muted">
          {joined([
            formatTime(entry.ts),
            entry.reason,
            entry.mode,
            entry.latency_ms != null && `${(entry.latency_ms / 1000).toFixed(1)} s`,
          ])}
        </span>
        {entry.error && <span className="text-xs text-danger"> failed</span>}
      </summary>
      <div className="mt-2 flex flex-col gap-2 text-xs">
        {entry.model && <p className="text-text-muted">Model: {entry.model}</p>}
        {entry.tools.length > 0 && <p className="text-text-muted">Tools: {entry.tools.join(', ')}</p>}
        {entry.error && <p className="break-words text-danger">{entry.error}</p>}
        {entry.draft && <LogText label="Draft" text={entry.draft} />}
        {entry.final && <LogText label="Sent" text={entry.final} />}
      </div>
    </details>
  )
}

function LogText({ label, text }: { label: string; text: string }) {
  return (
    <div>
      <p className="text-text-muted">{label}</p>
      <p className="whitespace-pre-wrap break-words rounded border border-border bg-card-alt p-2">{text}</p>
    </div>
  )
}

function LoadState({ query }: { query: { isPending: boolean; error: Error | null } }) {
  if (query.isPending) return <p className="text-sm text-text-muted">Loading…</p>
  if (query.error) return <p className="text-sm text-danger">{query.error.message}</p>
  return null
}
