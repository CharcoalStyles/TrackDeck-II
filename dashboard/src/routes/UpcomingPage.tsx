import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { api } from '../api/client'
import type { components } from '../api/schema'
import { useEventTypes } from '../hooks/useEventTypes'
import AlertsEditor from '../components/alerts/AlertsEditor'
import MailReview from '../components/mail/MailReview'
import Card from '../components/Card'

type UpcomingEvent = components['schemas']['UpcomingEvent']
type EventType = components['schemas']['EventType']
type AlertChoice = components['schemas']['AlertChoice']

const dayLabel = (epochSeconds: number) =>
  new Date(epochSeconds * 1000).toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' })

const timeLabel = (epochSeconds: number) =>
  new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

export default function UpcomingPage() {
  const query = useQuery({
    queryKey: ['upcoming'],
    queryFn: async () => {
      const { data, error } = await api.GET('/upcoming')
      if (error || !data) throw new Error()
      return data
    },
  })
  const types = useEventTypes().data ?? []
  const events = query.data ?? []

  const days: { day: string; events: UpcomingEvent[] }[] = []
  for (const event of events) {
    const day = dayLabel(event.start)
    if (days.at(-1)?.day !== day) days.push({ day, events: [] })
    days.at(-1)!.events.push(event)
  }

  return (
    <div className="flex w-full flex-col gap-4">
      <Card>
        <h2 className="mb-1 text-lg font-semibold">Upcoming</h2>
        <p className="text-sm text-text-muted">
          Everything on the calendar for the next three months, and when it rings. Change a type or its
          alerts here; the defaults for each type are in{' '}
          <Link to="/settings" className="text-accent hover:underline">
            Settings
          </Link>
          .
        </p>
      </Card>
      <MailReview />
      {query.isPending && <p className="text-sm text-text-muted">Loading...</p>}
      {query.isError && <p className="text-sm text-danger">Couldn't read the calendar. Try again in a minute.</p>}
      {query.isSuccess && events.length === 0 && (
        <p className="text-sm text-text-muted">Nothing on the calendar in the next three months.</p>
      )}
      {days.map(({ day, events }) => (
        <Card key={day}>
          <h3 className="mb-3 font-semibold">{day}</h3>
          <ul className="flex flex-col gap-5">
            {events.map((event) => (
              <EventRow key={event.uid} event={event} types={types} />
            ))}
          </ul>
        </Card>
      ))}
    </div>
  )
}

function EventRow({ event, types }: { event: UpcomingEvent; types: EventType[] }) {
  const queryClient = useQueryClient()
  const save = useMutation({
    mutationFn: async (change: Partial<AlertChoice>) => {
      const { error } = await api.PUT('/upcoming/{uid}', {
        params: { path: { uid: event.uid } },
        body: {
          type: event.type_guessed ? null : event.type,
          alerts: event.custom_alerts ? event.alerts : null,
          muted: event.muted,
          ...change,
        },
      })
      if (error) throw new Error()
    },
    // Wait for the fresh list, so the next change builds on this one.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['upcoming'] }),
  })
  const typeLabel = types.find((t) => t.id === event.type)?.label ?? event.type

  return (
    <li className="flex flex-col gap-2 sm:flex-row sm:gap-4">
      <span className="w-36 shrink-0 text-sm tabular-nums text-text-muted sm:pt-0.5">
        {event.all_day ? 'All day' : `${timeLabel(event.start)} – ${timeLabel(event.end)}`}
      </span>
      <div className="flex min-w-0 grow flex-col gap-2">
        <div className="break-words">
          {event.title}
          {event.location && <span className="text-sm text-text-muted"> · {event.location}</span>}
          {event.from_email && (
            <span className="ml-2 rounded bg-card-alt px-1 text-xs text-text-muted">from email</span>
          )}
          {event.repeats && (
            <span className="ml-2 rounded bg-card-alt px-1 text-xs text-text-muted">repeats, changes apply to all</span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
          <select
            aria-label={`Type of ${event.title}`}
            value={event.type_guessed ? '' : event.type}
            disabled={save.isPending}
            onChange={(e) => save.mutate({ type: e.target.value || null })}
            className="rounded border border-border bg-card-alt px-2 py-1 text-text-primary outline-none focus:border-accent"
          >
            <option value="">{event.type_guessed ? `${typeLabel} (guessed)` : 'Guess the type'}</option>
            {types.map((t) => (
              <option key={t.id} value={t.id}>
                {t.label}
              </option>
            ))}
          </select>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={event.muted}
              disabled={save.isPending}
              onChange={(e) => save.mutate({ muted: e.target.checked })}
            />
            Mute
          </label>
          {save.isError && <span className="text-danger">Couldn't save that.</span>}
        </div>
        {event.muted ? null : event.all_day ? (
          <p className="text-sm text-text-muted">Chimes once, when the morning message goes out.</p>
        ) : (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <AlertsEditor
              label={event.title}
              value={event.alerts}
              disabled={save.isPending}
              onChange={(alerts) => save.mutate({ alerts })}
            />
            {event.custom_alerts && (
              <button
                type="button"
                disabled={save.isPending}
                onClick={() => save.mutate({ alerts: null })}
                className="text-sm text-accent hover:underline disabled:opacity-50"
              >
                Back to defaults
              </button>
            )}
          </div>
        )}
      </div>
    </li>
  )
}
