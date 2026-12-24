import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { components } from '../../api/schema'
import Card from '../Card'

type FoundEvent = components['schemas']['FoundEvent']
type Correction = components['schemas']['Correction']

const inputClass =
  'w-full rounded border border-border bg-card-alt px-2 py-1 text-text-primary outline-none focus:border-accent'

const pad = (n: number) => String(n).padStart(2, '0')

// For a datetime-local input, in the browser's own time zone like every
// other time on the dashboard.
function inputTime(epochSeconds: number) {
  const d = new Date(epochSeconds * 1000)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function whenLabel(event: FoundEvent) {
  const start = new Date(event.start * 1000)
  const day = start.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })
  if (event.all_day) return `${day}, no time given`
  return `${day}, ${start.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`
}

// Events found in email that wait for a yes or no. Shows nothing when there are none.
export default function MailReview() {
  const query = useQuery({
    queryKey: ['mail-events'],
    queryFn: async () => {
      const { data, error } = await api.GET('/mail/events')
      if (error || !data) throw new Error()
      return data
    },
  })
  if (!query.data?.length) return null
  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Found in your email</h2>
      <p className="mb-4 text-sm text-text-muted">Not on your calendar until you say so.</p>
      <ul className="flex flex-col gap-5">
        {query.data.map((event) => (
          <ReviewRow key={event.id} event={event} />
        ))}
      </ul>
    </Card>
  )
}

function ReviewRow({ event }: { event: FoundEvent }) {
  const queryClient = useQueryClient()
  const [editing, setEditing] = useState(false)
  const [title, setTitle] = useState(event.title)
  const [start, setStart] = useState(event.all_day ? '' : inputTime(event.start))
  const [location, setLocation] = useState(event.location)
  const cancel = event.action === 'cancel'

  const answer = useMutation({
    mutationFn: async (reply: 'approve' | 'dismiss') => {
      const params = { path: { event_id: event.id } }
      const correction: Correction = editing
        ? {
            title: title !== event.title ? title : null,
            location: location !== event.location ? location : null,
            start: start && (event.all_day || start !== inputTime(event.start)) ? start : null,
          }
        : {}
      const { error } =
        reply === 'approve'
          ? await api.POST('/mail/events/{event_id}/approve', { params, body: correction })
          : await api.POST('/mail/events/{event_id}/dismiss', { params })
      if (error) {
        const detail = (error as { detail?: unknown }).detail
        throw new Error(typeof detail === 'string' ? detail : "Couldn't save that.")
      }
    },
    onSettled: () =>
      Promise.all(
        ['mail-events', 'mail-log', 'upcoming', 'today'].map((key) => queryClient.invalidateQueries({ queryKey: [key] })),
      ),
  })

  return (
    <li className="flex min-w-0 flex-col gap-2">
      <div className="break-words">
        {cancel && <span className="mr-2 rounded bg-card-alt px-1 text-xs text-danger">cancelled?</span>}
        {event.title}
        <span className="text-sm text-text-muted">
          {' '}
          · {whenLabel(event)}
          {event.location && ` · ${event.location}`}
        </span>
        {event.time_guessed && (
          <span className="ml-2 rounded bg-card-alt px-1 text-xs text-accent">check the time</span>
        )}
      </div>
      {event.quote && (
        <blockquote className="border-l-2 border-border-strong pl-3 text-sm break-words text-text-muted">
          {event.quote}
        </blockquote>
      )}
      <p className="text-sm break-words text-text-muted">
        {event.account}: {event.subject || '(no subject)'}, from {event.sender}
        {event.link.startsWith('https://') && (
          <>
            {' '}
            <a href={event.link} target="_blank" rel="noreferrer" className="text-accent hover:underline">
              Open email
            </a>
          </>
        )}
      </p>
      {editing && (
        <div className="grid gap-2 md:grid-cols-3">
          <input aria-label="Title" value={title} onChange={(e) => setTitle(e.target.value)} className={inputClass} />
          <input
            aria-label="Start"
            type="datetime-local"
            value={start}
            onChange={(e) => setStart(e.target.value)}
            className={inputClass}
          />
          <input
            aria-label="Location"
            placeholder="Location"
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            className={inputClass}
          />
        </div>
      )}
      <div className="flex flex-wrap items-center gap-4 text-sm">
        <button
          type="button"
          disabled={answer.isPending}
          onClick={() => answer.mutate('approve')}
          className="rounded bg-accent px-3 py-1 font-semibold text-black hover:bg-accent-hover disabled:opacity-50"
        >
          {cancel ? 'Take it off' : 'Add to calendar'}
        </button>
        <button
          type="button"
          disabled={answer.isPending}
          onClick={() => answer.mutate('dismiss')}
          className="text-text-primary hover:text-accent disabled:opacity-50"
        >
          {cancel ? 'Keep it' : 'Dismiss'}
        </button>
        {!cancel && !editing && (
          <button type="button" onClick={() => setEditing(true)} className="text-accent hover:underline">
            Edit first
          </button>
        )}
        {answer.isError && <span className="text-danger">{answer.error.message}</span>}
      </div>
    </li>
  )
}
