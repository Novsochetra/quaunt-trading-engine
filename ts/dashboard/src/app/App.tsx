import { RefreshProvider, useRefresh } from "../data/RefreshProvider";
import { LiveProvider } from "../live/LiveProvider";
import { PageHead } from "./PageHead";
import { TopBar } from "./TopBar";
import { useSection } from "./useSection";
import { useShortcuts } from "./useShortcuts";

function Dashboard() {
  const section = useSection();
  const { refresh } = useRefresh();

  useShortcuts(refresh);

  return (
    <>
      <TopBar activeKey={section.key} />
      <main id="main">
        <PageHead section={section} />
        <div key={section.key} className="layout view">
          <section.Page />
        </div>
      </main>
      <footer className="statusline">
        <span>all times UTC</span>
        <span>
          research &amp; paper-trading monitor · never places orders, approves strategies or changes risk settings
        </span>
      </footer>
    </>
  );
}

export function App() {
  return (
    <RefreshProvider>
      <LiveProvider>
        <Dashboard />
      </LiveProvider>
    </RefreshProvider>
  );
}
