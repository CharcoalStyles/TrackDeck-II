import { useState, type ReactNode } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { components } from '../api/schema'
import Card from '../components/Card'

type Day = components['schemas']['HistoryDay']
type Tab = 'days' | 'weekly' | 'monthly'

const TABS: { id: Tab; label: string }[] = [
  { id: 'days', label: 'Days' },
  { id: 'weekly', label: 'Weekly reviews' },
  { id: 'monthly', label: 'Monthly reviews' },
]

function formatDay(date: string) {
  return new Date(`${date}T12:00:00`).toLocaleDateString([], {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  })
}

// Everything the assistant has kept, to read back. Nothing here can be edited.
export default function HistoryPage() {
  const [tab, setTab] = useState<Tab>('days')

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-4">
      <div className="flex flex-wrap gap-2">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            aria-pressed={tab === t.id}
            onClick={() => setTab(t.id)}
            className={`rounded-lg border bg-card-alt px-3 py-2 text-sm hover:border-accent ${
              tab === t.id ? 'border-accent text-accent' : 'border-border'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>
      {tab === 'days' ? <Days /> : <Reviews key={tab} kind={tab} />}
    </div>
  )
}

function Message({ children }: { children: ReactNode }) {
  return (
    <Card>
      <p className="text-sm text-text-muted">{children}</p>
    </Card>
  )
}

function Days() {
  const query = useInfiniteQuery({
    queryKey: ['history', 'days'],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const { data } = await api.GET('/history/days', {
        params: { query: pageParam ? { before: pageParam } : {} },
      })
      if (!data) throw new Error('Could not load past days.')
      return data
    },
    getNextPageParam: (page) => (page.has_more ? page.days.at(-1)?.date : undefined),
  })

  if (query.isPending) return <Message>Loading...</Message>
  if (!query.data) return <Message>Could not load past days.</Message>
  const days = query.data.pages.flatMap((page) => page.days)
  if (days.length === 0) return <Message>Nothing recorded yet.</Message>

  return (
    <>
      {days.map((day) => (
        <DayCard key={day.date} day={day} />
      ))}
      {query.hasNextPage && (
        <button
          type="button"
          disabled={query.isFetchingNextPage}
          onClick={() => query.fetchNextPage()}
          className="self-center rounded-lg border border-border bg-card-alt px-3 py-2 text-sm hover:border-accent"
        >
          {query.isFetchingNextPage ? 'Loading...' : 'Show older days'}
        </button>
      )}
    </>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mt-4">
      <h3 className="mb-1 text-sm font-semibold text-text-muted">{title}</h3>
      {children}
    </section>
  )
}

function DayCard({ day }: { day: Day }) {
  const { captures, checkins, plan, evening } = day
  return (
    <Card>
      <h2 className="text-lg font-semibold">{formatDay(day.date)}</h2>

      {captures.length > 0 && (
        <Section title="Captures">
          <ul className="flex flex-col gap-1 text-sm">
            {captures.map((c) => (
              <li key={c.id} className="flex gap-3">
                <span className="tabular-nums text-text-muted">{c.time}</span>
                <span className="min-w-0 break-words">
                  {c.text}
                  <span className="text-text-muted">
                    {c.due && ` · due ${c.due}`}
                    {c.done ? ' · done' : ' · open'}
                  </span>
                </span>
              </li>
            ))}
          </ul>
        </Section>
      )}

      {checkins.length > 0 && (
        <Section title="Check-ins">
          <ul className="flex flex-col gap-3 text-sm">
            {checkins.map((c) => (
              <li key={`${c.time}-${c.prompt}`} className="flex gap-3">
                <span className="tabular-nums text-text-muted">{c.time}</span>
                <div className="min-w-0">
                  <p className="text-text-muted">{c.prompt}</p>
                  <p className="whitespace-pre-wrap break-words">{c.answer}</p>
                </div>
              </li>
            ))}
          </ul>
        </Section>
      )}

      {plan && (plan.schedule || plan.tasks.length > 0) && (
        <Section title="Day plan">
          {plan.schedule ? (
            <p className="whitespace-pre-wrap text-sm tabular-nums">{plan.schedule}</p>
          ) : (
            <ul className="text-sm">
              {plan.tasks.map((t, i) => (
                <li key={i}>
                  {t.task} <span className="text-text-muted">· {t.minutes} min</span>
                </li>
              ))}
            </ul>
          )}
        </Section>
      )}

      {plan && plan.reflection.length > 0 && (
        <Section title="How it went">
          <dl className="flex flex-col gap-2 text-sm">
            {plan.reflection.map((r) => (
              <div key={r.label}>
                <dt className="text-text-muted">{r.label}</dt>
                <dd className="whitespace-pre-wrap break-words">{r.text}</dd>
              </div>
            ))}
          </dl>
        </Section>
      )}

      {evening && (
        <details className="mt-4 text-sm">
          <summary className="cursor-pointer font-semibold text-text-muted hover:text-accent">Evening message</summary>
          <p className="mt-1 whitespace-pre-wrap break-words">{evening}</p>
        </details>
      )}
    </Card>
  )
}

function Reviews({ kind }: { kind: 'weekly' | 'monthly' }) {
  const query = useQuery({
    queryKey: ['history', 'reviews', kind],
    queryFn: async () => {
      const { data } = await api.GET('/history/reviews', { params: { query: { kind } } })
      if (!data) throw new Error('Could not load reviews.')
      return data
    },
  })

  if (query.isPending) return <Message>Loading...</Message>
  if (!query.data) return <Message>Could not load the reviews.</Message>
  if (query.data.length === 0) {
    return <Message>No {kind} reviews yet. The next one shows up here once it has been written.</Message>
  }
  return query.data.map((review) => (
    <Card key={review.period}>
      <h2 className="mb-3 text-lg font-semibold">{review.title}</h2>
      <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">{review.body}</p>
    </Card>
  ))
}
