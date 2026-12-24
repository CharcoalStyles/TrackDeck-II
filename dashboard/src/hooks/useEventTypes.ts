import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

// The types an event can have, each with its default alerts.
export function useEventTypes() {
  return useQuery({
    queryKey: ['event-types'],
    queryFn: async () => {
      const { data, error } = await api.GET('/upcoming/types')
      if (error || !data) throw new Error()
      return data
    },
  })
}
