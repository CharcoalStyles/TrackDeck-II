import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import RequireAuth from './components/RequireAuth'
import AppShell from './components/layout/AppShell'
import LoginPage from './routes/LoginPage'
import HomePage from './routes/HomePage'
import ChatPage from './routes/ChatPage'
import SettingsPage from './routes/SettingsPage'
import RemindersPage from './routes/RemindersPage'
import UpcomingPage from './routes/UpcomingPage'
import EmailPage from './routes/EmailPage'
import DayPlanningPage from './routes/DayPlanningPage'
import HistoryPage from './routes/HistoryPage'
import AdminPage from './routes/AdminPage'

// Keeps ?date= so an old link still opens the right day.
function ReflectionRedirect() {
  const { search } = useLocation()
  return <Navigate to={`/day-planning${search}`} replace />
}

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route element={<RequireAuth />}>
        <Route element={<AppShell />}>
          <Route path="/" element={<HomePage />} />
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/reminders" element={<RemindersPage />} />
          <Route path="/upcoming" element={<UpcomingPage />} />
          <Route path="/email" element={<EmailPage />} />
          <Route path="/day-planning" element={<DayPlanningPage />} />
          <Route path="/admin" element={<AdminPage />} />
          {/* Addresses that older pushes, emails and bookmarks still use. */}
          <Route path="/captures" element={<Navigate to="/" replace />} />
          <Route path="/reflection" element={<ReflectionRedirect />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Route>
    </Routes>
  )
}
