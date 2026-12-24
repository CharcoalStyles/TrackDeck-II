import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'

export default function CheckMailButton({ checking }: { checking: boolean }) {
  const queryClient = useQueryClient()
  const check = useMutation({
    mutationFn: async () => {
      const { error } = await api.POST('/mail/check')
      if (error) throw new Error()
      await new Promise((resolve) => setTimeout(resolve, 1000)) // it starts in the background
    },
    onSettled: () =>
      Promise.all(
        ['mail', 'mail-log', 'mail-events'].map((key) => queryClient.invalidateQueries({ queryKey: [key] })),
      ),
  })
  return (
    <div className="flex items-center gap-4 text-sm">
      <button
        type="button"
        disabled={check.isPending || checking}
        onClick={() => check.mutate()}
        className="rounded bg-accent px-3 py-1 font-semibold text-black hover:bg-accent-hover disabled:opacity-50"
      >
        {checking ? 'Checking...' : 'Check now'}
      </button>
      {check.isError && <span className="text-danger">Couldn't start the check.</span>}
    </div>
  )
}
