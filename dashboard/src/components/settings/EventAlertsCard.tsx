import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { api } from '../../api/client'
import { useEventTypes } from '../../hooks/useEventTypes'
import AlertsEditor from '../alerts/AlertsEditor'
import Card from '../Card'
import SaveStatus from '../SaveStatus'

// Default alerts per type of event. Each change saves on its own.
export default function EventAlertsCard() {
  const queryClient = useQueryClient()
  const types = useEventTypes()
  const save = useMutation({
    mutationFn: async (change: Record<string, number[]>) => {
      const { error } = await api.POST('/settings', { body: { default_event_alerts: change } })
      if (error) throw new Error()
    },
    onSettled: () =>
      Promise.all(['event-types', 'upcoming'].map((key) => queryClient.invalidateQueries({ queryKey: [key] }))),
  })

  return (
    <Card>
      <h2 className="mb-1 text-lg font-semibold">Event alerts</h2>
      <p className="mb-4 text-sm text-text-muted">
        How long before each type of event the device rings. The type is guessed from the title, and you can
        change it, or one event's alerts, on{' '}
        <Link to="/upcoming" className="text-accent hover:underline">
          Upcoming
        </Link>
        . An event that has its own reminder rings then too.
      </p>
      <div className="flex flex-col gap-3">
        {(types.data ?? []).map((type) => (
          <div key={type.id} className="flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-4">
            <span className="w-32 shrink-0 text-sm text-text-muted">{type.label}</span>
            <AlertsEditor
              label={type.label}
              value={type.default_alerts}
              disabled={save.isPending}
              onChange={(alerts) => save.mutate({ [type.id]: alerts })}
            />
          </div>
        ))}
      </div>
      <SaveStatus
        state={save.isPending ? 'saving' : save.isError ? 'error' : save.isSuccess ? 'saved' : 'idle'}
      />
    </Card>
  )
}
