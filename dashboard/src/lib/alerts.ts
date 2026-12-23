// Alert times are minutes before an event starts, as the backend stores them
// (backend/utils/event_types.py).
export const UNITS = [
  { label: 'minutes', minutes: 1 },
  { label: 'hours', minutes: 60 },
  { label: 'days', minutes: 1440 },
]

export const MAX_ALERTS = 6
export const MAX_ALERT_MINUTES = 14 * 1440

const count = (n: number, unit: string) => `${n} ${unit}${n === 1 ? '' : 's'}`

export function alertLabel(minutes: number) {
  if (minutes === 0) return 'At the start'
  const days = Math.floor(minutes / 1440)
  const hours = Math.floor((minutes % 1440) / 60)
  const rest = minutes % 60
  return [days && count(days, 'day'), hours && count(hours, 'hour'), rest && `${rest} min`]
    .filter(Boolean)
    .join(' ')
}
