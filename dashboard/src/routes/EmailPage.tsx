import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { components } from '../api/schema'
import Card from '../components/Card'
import MailReview from '../components/mail/MailReview'
import CheckMailButton from '../components/mail/CheckMailButton'

type LoggedMail = components['schemas']['LoggedMail']
type Problem = components['schemas']['Problem']
type Group = keyof typeof GROUPS

const PAGE_SIZE = 50

const GROUPS = {
  event: 'On the calendar',
  asked: 'Asked you',
  known: 'Already known or past',
  nothing: 'No event',
  waiting: 'Waiting for the model',
  failed: "Couldn't be read",
}

const OUTCOMES: Record<string, { label: string; tone: string }> = {
  added: { label: 'Added', tone: 'text-accent' },
  updated: { label: 'Updated', tone: 'text-accent' },
  review: { label: 'Asked you', tone: 'text-text-primary' },
  known: { label: 'Already known', tone: 'text-text-muted' },
  past: { label: 'Past', tone: 'text-text-muted' },
  nothing: { label: 'No event', tone: 'text-text-muted' },
  sent: { label: 'Sent by you', tone: 'text-text-muted' },
  waiting: { label: 'Waiting', tone: 'text-text-primary' },
  failed: { label: "Couldn't read", tone: 'text-danger' },
}

const when = (epochSeconds: number) =>
  new Date(epochSeconds * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })

// Every email looked at for events, what came of it and why (backend/jobs/mail_ingest.py).
export default function EmailPage() {
  const [group, setGroup] = useState<Group | null>(null)
  const status = useQuery({
    queryKey: ['mail'],
    queryFn: async () => {
      const { data, error } = await api.GET('/mail')
      if (error || !data) throw new Error()
      return data
    },
    refetchInterval: (q) => (q.state.data?.checking ? 3000 : 30000),
  })
  const checking = status.data?.checking ?? false
  const log = useInfiniteQuery({
    queryKey: ['mail-log', group],
    initialPageParam: 0,
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET('/mail/log', {
        params: { query: { group: group ?? undefined, limit: PAGE_SIZE, offset: pageParam } },
      })
      if (error || !data) throw new Error()
      return data
    },
    getNextPageParam: (last, pages) => (last.mails.length === PAGE_SIZE ? pages.length * PAGE_SIZE : undefined),
    placeholderData: keepPreviousData,
    refetchInterval: checking ? 5000 : 30000,
  })
  const counts = log.data?.pages[0].counts
  const total = counts ? Object.values(counts).reduce((a, b) => a + b, 0) : 0
  // New mail arriving between two pages can repeat an email across them.
  const mails = [
    ...new Map(log.data?.pages.flatMap((p) => p.mails).map((m) => [`${m.account}/${m.message_id}`, m])).values(),
  ]

  const chip = (value: Group | null, label: string, count: number) => (
    <button
      key={label}
      type="button"
      aria-pressed={group === value}
      onClick={() => setGroup(value)}
      className={`rounded border px-2 py-1 text-sm ${
        group === value ? 'border-accent text-accent' : 'border-border text-text-muted hover:text-text-primary'
      }`}
    >
      {label} <span className="tabular-nums">{count}</span>
    </button>
  )

  return (
    <div className="flex w-full flex-col gap-4">
      <Card>
        <h2 className="mb-1 text-lg font-semibold">Email</h2>
        <p className="mb-4 text-sm text-text-muted">
          Every email checked for events, what came of it and why. The mailboxes themselves are in{' '}
          <Link to="/settings" className="text-accent hover:underline">
            Settings
          </Link>
          .
        </p>
        <CheckMailButton checking={checking} />
      </Card>
      {!!status.data?.problems.length && <Problems problems={status.data.problems} />}
      <MailReview />
      <Card>
        <div className="mb-4 flex flex-wrap gap-2">
          {chip(null, 'All', total)}
          {(Object.keys(GROUPS) as Group[]).map((g) => chip(g, GROUPS[g], counts?.[g] ?? 0))}
        </div>
        {log.isPending && <p className="text-sm text-text-muted">Loading...</p>}
        {log.isError && <p className="text-sm text-danger">Couldn't load the emails.</p>}
        {log.isSuccess && mails.length === 0 && (
          <p className="text-sm text-text-muted">{total ? 'None of these.' : 'No email has been checked yet.'}</p>
        )}
        <ul className="divide-y divide-border">
          {mails.map((mail) => (
            <MailRow key={`${mail.account}/${mail.message_id}`} mail={mail} />
          ))}
        </ul>
        {log.hasNextPage && (
          <button
            type="button"
            disabled={log.isFetchingNextPage}
            onClick={() => log.fetchNextPage()}
            className="mt-4 text-sm text-accent hover:underline disabled:opacity-50"
          >
            {log.isFetchingNextPage ? 'Loading...' : 'Show more'}
          </button>
        )}
      </Card>
    </div>
  )
}

function Problems({ problems }: { problems: Problem[] }) {
  const ongoing = problems.filter((p) => p.solved_at == null)
  const solved = problems.filter((p) => p.solved_at != null)
  const row = (p: Problem) => (
    <li key={p.id} className="break-words">
      <span className={p.solved_at == null ? 'text-danger' : 'text-text-primary'}>
        {p.source}: {p.message}
      </span>
      <span className="text-text-muted">
        {' '}
        · {p.times > 1 ? `${p.times} times, ${when(p.first_at)} to ${when(p.last_at)}` : when(p.last_at)}
        {p.solved_at != null && `, working again ${when(p.solved_at)}`}
      </span>
    </li>
  )
  return (
    <Card>
      <h2 className="mb-2 text-lg font-semibold">Problems</h2>
      {ongoing.length ? (
        <ul className="flex flex-col gap-2 text-sm">{ongoing.map(row)}</ul>
      ) : (
        <p className="text-sm text-text-muted">Nothing is wrong right now.</p>
      )}
      {solved.length > 0 && (
        <details className="mt-3 text-sm">
          <summary className="cursor-pointer text-text-muted">Earlier ({solved.length})</summary>
          <ul className="mt-2 flex flex-col gap-2">{solved.map(row)}</ul>
        </details>
      )}
    </Card>
  )
}

function MailRow({ mail }: { mail: LoggedMail }) {
  const outcome = OUTCOMES[mail.outcome] ?? { label: mail.outcome, tone: 'text-text-muted' }
  const summary = mail.found.map((f) => f.what).join('; ') || mail.note || mail.why
  return (
    <li>
      <details>
        <summary className="flex cursor-pointer list-none flex-col gap-1 py-3 sm:flex-row sm:gap-4">
          <span className={`w-28 shrink-0 text-sm ${outcome.tone}`}>{outcome.label}</span>
          <span className="min-w-0 grow break-words">
            {mail.subject || '(no subject)'}
            <span className="text-sm text-text-muted"> · {mail.sender || 'sender unknown'}</span>
            {summary && <span className="block text-sm text-text-muted">{summary}</span>}
          </span>
          <span className="shrink-0 text-sm text-text-muted">
            {mail.account}, {when(mail.received_at)}
          </span>
        </summary>
        <MailDetail mail={mail} />
      </details>
    </li>
  )
}

const preClass = 'mt-1 max-h-72 overflow-auto rounded bg-card-alt p-3 text-xs break-words whitespace-pre-wrap'

function MailDetail({ mail }: { mail: LoggedMail }) {
  const line = (label: string, text: ReactNode) => (
    <p className="break-words">
      <span className="text-text-muted">{label}: </span>
      {text}
    </p>
  )
  return (
    <div className="flex flex-col gap-2 pb-4 text-sm sm:pl-32">
      {mail.why && line(mail.model || mail.outcome === 'waiting' ? 'Sent to the model because' : 'Why', mail.why)}
      {mail.model &&
        line('Read by', `${mail.model}${mail.seconds != null ? `, in ${mail.seconds} seconds` : ''}`)}
      {mail.note && line("The model's reason", mail.note)}
      {mail.found.map((f, i) => (
        <div key={i}>
          {line(OUTCOMES[f.outcome]?.label ?? f.outcome, `${f.what}. ${f.why}`)}
          {f.quote && <blockquote className="border-l-2 border-border-strong pl-3 text-text-muted">{f.quote}</blockquote>}
        </div>
      ))}
      {mail.rejected.map((r, i) => (
        <div key={i}>
          {line('Thrown out', `${r.title || '(no title)'}, ${r.date || 'no date'}. ${r.why}`)}
          {r.quote && <blockquote className="border-l-2 border-border-strong pl-3 text-text-muted">{r.quote}</blockquote>}
        </div>
      ))}
      {mail.error && line('Error', <span className="text-danger">{mail.error}</span>)}
      {mail.attempts > 0 && line('Failed tries', mail.attempts)}
      {line('Dealt with', when(mail.handled_at))}
      {mail.link.startsWith('https://') && (
        <a href={mail.link} target="_blank" rel="noreferrer" className="self-start text-accent hover:underline">
          Open email
        </a>
      )}
      {mail.body && (
        <details>
          <summary className="cursor-pointer text-text-muted">What the model was given to read</summary>
          <pre className={preClass}>{mail.body}</pre>
        </details>
      )}
      {mail.answer && (
        <details>
          <summary className="cursor-pointer text-text-muted">The model's full answer</summary>
          <pre className={preClass}>{mail.answer}</pre>
        </details>
      )}
    </div>
  )
}
