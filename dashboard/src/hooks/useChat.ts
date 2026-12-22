import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { api } from '../api/client'

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
  loading?: boolean
}

interface SendTextResult {
  reply: string
  thread_id: string
}

export interface ThreadSize {
  message_count: number
  estimated_tokens: number
  budget_tokens: number
}

interface UseChatOptions {
  threadId: string | null
  // Shown before a conversation starts, not when an empty thread is opened.
  greeting?: string | null
  onReply?: (data: SendTextResult) => void
}

// Local message state, not a Query cache: one history fetch on thread switch,
// then optimistic append/replace on send, with no refetch after replying.
export function useChat({
  threadId,
  greeting = null,
  onReply,
}: UseChatOptions) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [isLoadingHistory, setIsLoadingHistory] = useState(false)
  const [size, setSize] = useState<ThreadSize | null>(null)
  // The thread a send actually targets — starts as the threadId prop but
  // gets pinned to the real minted id after a null-threadId send's first
  // reply.
  const effectiveThreadId = useRef<string | null>(threadId)

  useEffect(() => {
    effectiveThreadId.current = threadId
    let cancelled = false

    async function load() {
      if (!threadId) {
        setMessages(greeting ? [{ role: 'assistant', content: greeting }] : [])
        setSize(null)
        return
      }
      setIsLoadingHistory(true)
      try {
        const { data } = await api.GET('/threads/{thread_id}/messages', {
          params: { path: { thread_id: threadId } },
        })
        if (cancelled) return
        // Backend only ever emits "user"/"assistant" (agent/runtime.py's
        // get_thread_messages), but the Pydantic model declares role as a
        // plain str, so narrow it here rather than widening ChatMessage.
        const history = (data?.messages ?? []) as ChatMessage[]
        setMessages(history)
      } finally {
        if (!cancelled) setIsLoadingHistory(false)
      }
      const { data: sizeData } = await api.GET('/threads/{thread_id}/size', {
        params: { path: { thread_id: threadId } },
      })
      if (!cancelled) setSize(sizeData ?? null)
    }
    load()
    return () => {
      cancelled = true
    }
    // greeting is only read on thread switch, not a live dependency
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [threadId])

  const sendMutation = useMutation({
    mutationFn: async (text: string) => {
      const { data, error } = await api.POST('/text', {
        body: {
          text,
          thread_id: effectiveThreadId.current,
          one_shot: false,
        },
      })
      if (error || !data) throw new Error('Send failed')
      return data
    },
  })

  async function send(text: string) {
    const trimmed = text.trim()
    if (!trimmed) return

    setMessages((prev) => [
      ...prev,
      { role: 'user', content: trimmed },
      { role: 'assistant', content: '...', loading: true },
    ])

    try {
      const data = await sendMutation.mutateAsync(trimmed)
      effectiveThreadId.current = data.thread_id
      setMessages((prev) => {
        const next = [...prev]
        next[next.length - 1] = { role: 'assistant', content: data.reply }
        return next
      })
      const { data: sizeData } = await api.GET('/threads/{thread_id}/size', {
        params: { path: { thread_id: data.thread_id } },
      })
      setSize(sizeData ?? null)
      onReply?.(data)
    } catch {
      setMessages((prev) => {
        const next = [...prev]
        next[next.length - 1] = {
          role: 'assistant',
          content: '(Something went wrong sending that — try again.)',
        }
        return next
      })
    }
  }

  async function clearConversation() {
    const id = effectiveThreadId.current
    if (!id) return
    await api.DELETE('/threads/{thread_id}/messages', { params: { path: { thread_id: id } } })
    setMessages(greeting ? [{ role: 'assistant', content: greeting }] : [])
    const { data: sizeData } = await api.GET('/threads/{thread_id}/size', {
      params: { path: { thread_id: id } },
    })
    setSize(sizeData ?? null)
  }

  return {
    messages,
    isLoadingHistory,
    send,
    isSending: sendMutation.isPending,
    size,
    clearConversation,
  }
}
