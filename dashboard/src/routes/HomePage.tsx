import { useState } from 'react'
import Card from '../components/Card'
import CapturesList from '../components/captures/CapturesList'
import MailReview from '../components/mail/MailReview'
import TodayPane from '../components/today/TodayPane'

export default function HomePage() {
  const [showEarlier, setShowEarlier] = useState(false)
  return (
    <div className="grid w-full grid-cols-1 content-start gap-4 md:grid-cols-2">
      <div className="empty:hidden md:col-span-2">
        <MailReview />
      </div>
      <TodayPane />
      <Card className="flex flex-col gap-3">
        <div className="flex items-baseline justify-between">
          <h2 className="text-lg font-semibold">Captures</h2>
          <button
            type="button"
            onClick={() => setShowEarlier((v) => !v)}
            className="text-sm text-accent hover:underline"
          >
            {showEarlier ? 'Show less' : 'Show last 30 days'}
          </button>
        </div>
        <CapturesList days={showEarlier ? 30 : 2} />
      </Card>
    </div>
  )
}
