import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { components } from '../../api/schema'
import Card from '../Card'

type MailAccount = components['schemas']['MailAccount']
type SignInCode = components['schemas']['SignInCode']

const SETTINGS: Record<string, string> = {
  personal: 'PERSONAL_IMAP_USERNAME and PERSONAL_IMAP_PASSWORD',
  gmail: 'GMAIL_ADDRESS and GMAIL_APP_PASSWORD',
  outlook: 'OUTLOOK_CLIENT_ID',
}

function errorText(error: unknown, fallback: string) {
  const detail = (error as { detail?: unknown } | undefined)?.detail
  return typeof detail === 'string' ? detail : fallback
}

// The mailboxes events are read from (backend/jobs/mail_ingest.py).
export default function EmailAccountsCard() {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['mail'],
    queryFn: async () => {
      const { data, error } = await api.GET('/mail')
      if (error || !data) throw new Error()
      return data
    },
    refetchInterval: (q) => (q.state.data?.checking ? 3000 : 30000),
  })
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['mail'] })
  const check = useMutation({
    mutationFn: async () => {
      const { error } = await api.POST('/mail/check')
      if (error) throw new Error()
      await new Promise((resolve) => setTimeout(resolve, 1000)) // it starts in the background
    },
    onSettled: refresh,
  })
  const data = query.data
  const active = data?.accounts.some((a) => a.signed_in)

  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Email</h2>
      <p className="mb-4 text-sm text-text-muted">
        New mail is checked for events every 15 minutes, without changing anything in the mailbox. Bookings and
        invitations go on the calendar; anything less certain asks you first. The mailbox logins are set in the
        server's .env.docker file.
      </p>
      {query.isError && <p className="text-sm text-danger">Couldn't load the mailboxes.</p>}
      <ul className="flex flex-col gap-3">
        {data?.accounts.map((account) => (
          <AccountRow key={account.id} account={account} onChange={refresh} />
        ))}
      </ul>
      {active && data && (
        <div className="mt-4 flex flex-wrap items-center gap-4 text-sm">
          <button
            type="button"
            disabled={check.isPending || data.checking}
            onClick={() => check.mutate()}
            className="rounded bg-accent px-3 py-1 font-semibold text-black hover:bg-accent-hover disabled:opacity-50"
          >
            {data.checking ? 'Checking...' : 'Check now'}
          </button>
          {data.waiting > 0 && (
            <span className="text-text-muted">
              {data.waiting} email{data.waiting === 1 ? '' : 's'} still to be read by the writer model
            </span>
          )}
          {check.isError && <span className="text-danger">Couldn't start the check.</span>}
        </div>
      )}
      {!!data?.failed.length && (
        <div className="mt-4 text-sm">
          <p className="text-text-muted">These looked like bookings but couldn't be read, so check them yourself:</p>
          <ul className="mt-1 list-disc pl-5">
            {data.failed.map((mail, i) => (
              <li key={i} className="break-words">
                {mail.link.startsWith('https://') ? (
                  <a href={mail.link} target="_blank" rel="noreferrer" className="text-accent hover:underline">
                    {mail.subject || '(no subject)'}
                  </a>
                ) : (
                  mail.subject || '(no subject)'
                )}
                {mail.sender && <span className="text-text-muted"> from {mail.sender}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </Card>
  )
}

function accountState(account: MailAccount) {
  if (!account.configured) return `Off. Set ${SETTINGS[account.id]} to turn it on.`
  if (!account.signed_in) return 'Not signed in.'
  if (account.last_ok == null) return 'Not checked yet.'
  return `Last checked ${new Date(account.last_ok * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}`
}

function AccountRow({ account, onChange }: { account: MailAccount; onChange: () => void }) {
  return (
    <li className="flex flex-col gap-1 sm:flex-row sm:gap-4">
      <span className="w-24 shrink-0">{account.label}</span>
      <div className="flex min-w-0 flex-col gap-2 text-sm">
        <span className="text-text-muted">{accountState(account)}</span>
        {account.error && <span className="break-words text-danger">{account.error}</span>}
        {account.id === 'outlook' && account.configured && (
          <OutlookSignIn signedIn={account.signed_in} onChange={onChange} />
        )}
      </div>
    </li>
  )
}

function OutlookSignIn({ signedIn, onChange }: { signedIn: boolean; onChange: () => void }) {
  const [code, setCode] = useState<SignInCode | null>(null)
  const [error, setError] = useState('')

  const start = async () => {
    setError('')
    const { data, error } = await api.POST('/mail/outlook/sign-in')
    if (data) setCode(data)
    else setError(errorText(error, "Couldn't start the sign-in."))
  }
  const signOut = async () => {
    const { error } = await api.POST('/mail/outlook/sign-out')
    if (error) setError("Couldn't sign out.")
    onChange()
  }

  // While a code is showing, ask whether it has been entered.
  useEffect(() => {
    if (!code) return
    const timer = setInterval(async () => {
      const { data, error } = await api.POST('/mail/outlook/sign-in/finish')
      if (!data && !error) return
      if (data && !data.signed_in) return
      setCode(null)
      if (error) setError(errorText(error, 'The sign-in did not go through.'))
      onChange()
    }, code.interval * 1000)
    return () => clearInterval(timer)
  }, [code, onChange])

  return (
    <>
      {code ? (
        <span>
          Enter <strong className="font-mono text-base select-all">{code.user_code}</strong> at{' '}
          <a href={code.verification_uri} target="_blank" rel="noreferrer" className="text-accent hover:underline">
            {code.verification_uri}
          </a>
          . This page notices when you're done.
        </span>
      ) : (
        <button
          type="button"
          onClick={signedIn ? signOut : start}
          className="self-start text-accent hover:underline"
        >
          {signedIn ? 'Sign out' : 'Sign in to Outlook'}
        </button>
      )}
      {error && <span className="text-danger">{error}</span>}
    </>
  )
}
