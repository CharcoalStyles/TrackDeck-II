import { useRef } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useLogout } from "../../hooks/useAuth";

const navLinkClass = ({ isActive }: { isActive: boolean }) =>
  `px-1 pb-0.5 ${isActive ? "border-b-2 border-accent text-accent" : "text-text-primary hover:text-accent"}`;

export default function AppShell() {
  const logout = useLogout();
  const location = useLocation();
  const mobileMenuRef = useRef<HTMLDetailsElement>(null);
  const current = PAGES.find((p) => p.to === location.pathname)?.label;

  return (
    <div className="flex flex-col h-dvh bg-base text-text-primary">
      <header className="flex flex-wrap h-14 items-center gap-4 border-b border-border bg-header px-4 py-3">
        <h1 className="text-lg font-semibold">TRACKdeck</h1>
        <nav className="flex flex-wrap grow items-center gap-4 text-sm">
          <div className="md:flex flex-wrap grow hidden gap-4">
            <MainNav />
          </div>
          <div className="flex grow md:hidden flex-wrap gap-4">
            <details
              ref={mobileMenuRef}
              className="relative"
              onClick={(e) => {
                if ((e.target as HTMLElement).closest("a"))
                  mobileMenuRef.current?.removeAttribute("open");
              }}>
              <summary
                className="cursor-pointer list-none border-b-2 border-accent px-1 pb-0.5 text-accent">
                {current ?? "Menu"} ▾
              </summary>
              <div className="absolute left-0 z-10 mt-2 flex w-44 flex-col gap-1 rounded border border-border bg-card p-2 shadow-lg">
                <MainNav />
              </div>
            </details>
          </div>
          <a
            href="#"
            onClick={(e) => {
              e.preventDefault();
              logout.mutate();
            }}
            className="px-1 pb-0.5 text-text-primary hover:text-accent">
            Log out
          </a>
        </nav>
      </header>
      <main className="p-4 flex flex-1 min-h-0 overflow-y-auto ">
        <Outlet />
      </main>
    </div>
  );
}

const PAGES = [
  { to: "/", label: "Home" },
  { to: "/chat", label: "Chat" },
  { to: "/upcoming", label: "Upcoming" },
  { to: "/email", label: "Email" },
  { to: "/reminders", label: "Reminders" },
  { to: "/day-planning", label: "Day planning" },
  { to: "/history", label: "History" },
  { to: "/settings", label: "Settings" },
  { to: "/admin", label: "Admin" },
];

const MainNav = () => (
  <>
    {PAGES.map((page) => (
      <NavLink key={page.to} to={page.to} end={page.to === "/"} className={navLinkClass}>
        {page.label}
      </NavLink>
    ))}
  </>
);
