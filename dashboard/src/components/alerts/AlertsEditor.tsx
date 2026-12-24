import { useState } from 'react'
import { alertLabel, MAX_ALERT_MINUTES, MAX_ALERTS, UNITS } from '../../lib/alerts'

interface AlertsEditorProps {
  // Names the list for screen readers, e.g. the event's title.
  label: string
  value: number[]
  onChange: (alerts: number[]) => void
  disabled?: boolean
}

// Alert times as removable chips, with a small form to add one.
export default function AlertsEditor({ label, value, onChange, disabled }: AlertsEditorProps) {
  const [adding, setAdding] = useState(false)
  const [amount, setAmount] = useState('30')
  const [unit, setUnit] = useState(1)

  const minutes = Math.round(Number(amount) * unit)
  const valid = amount.trim() !== '' && minutes >= 0 && minutes <= MAX_ALERT_MINUTES

  const add = () => {
    if (!valid) return
    setAdding(false)
    if (!value.includes(minutes)) onChange([...value, minutes].sort((a, b) => b - a))
  }

  return (
    <div role="group" aria-label={`Alerts for ${label}`} className="flex flex-wrap items-center gap-2 text-sm">
      {value.length === 0 && !adding && <span className="text-text-muted">No alerts</span>}
      {value.map((m) => (
        <span key={m} className="flex items-center rounded border border-border bg-card-alt pl-2">
          {alertLabel(m)}
          <button
            type="button"
            disabled={disabled}
            aria-label={`Remove the ${alertLabel(m)} alert`}
            onClick={() => onChange(value.filter((v) => v !== m))}
            className="px-2 py-1 text-text-muted hover:text-danger disabled:opacity-50"
          >
            ×
          </button>
        </span>
      ))}
      {adding ? (
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            add()
          }}
        >
          <input
            type="number"
            min={0}
            step="any"
            autoFocus
            aria-label="How long before"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            className={`${fieldClass} w-20`}
          />
          <select aria-label="Unit" value={unit} onChange={(e) => setUnit(Number(e.target.value))} className={fieldClass}>
            {UNITS.map((u) => (
              <option key={u.label} value={u.minutes}>
                {u.label}
              </option>
            ))}
          </select>
          <span className="text-text-muted">before</span>
          <button type="submit" disabled={!valid || disabled} className={buttonClass}>
            Add
          </button>
          <button type="button" onClick={() => setAdding(false)} className={buttonClass}>
            Cancel
          </button>
          {!valid && <span className="text-xs text-danger">Up to 14 days before.</span>}
        </form>
      ) : (
        value.length < MAX_ALERTS && (
          <button type="button" disabled={disabled} onClick={() => setAdding(true)} className={buttonClass}>
            + Alert
          </button>
        )
      )}
    </div>
  )
}

const fieldClass =
  'rounded border border-border bg-card-alt px-2 py-1 text-text-primary outline-none focus:border-accent'
const buttonClass =
  'rounded border border-border bg-card-alt px-2 py-1 text-text-primary hover:border-accent disabled:opacity-50'
