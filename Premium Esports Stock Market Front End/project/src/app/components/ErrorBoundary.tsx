import { Component, type ErrorInfo, type ReactNode } from 'react';

// Catches a crash while drawing any part of the page so people get a way out instead of a blank screen. Most crashes are
// a one-off (odd data, a stale cached copy from before an update), so "Reload" fixes them; "Clear saved data and reload"
// also wipes this site's saved copy of pages, which fixes the rest.
interface State { failed: boolean }

export class ErrorBoundary extends Component<{ children: ReactNode }, State> {
  state: State = { failed: false };

  static getDerivedStateFromError(): State { return { failed: true }; }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('Page crashed:', error, info.componentStack);
  }

  private clearAndReload = () => {
    try {
      for (const k of Object.keys(localStorage)) if (k.startsWith('forecast_response_cache')) localStorage.removeItem(k);
      sessionStorage.clear();
    } catch { /* storage unavailable */ }
    window.location.reload();
  };

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="min-h-screen flex items-center justify-center p-6" style={{ background: 'var(--background, #020610)' }}>
        <div className="max-w-md w-full rounded-2xl border border-border p-6 text-center" style={{ background: 'var(--card, #0b1220)' }}>
          <p className="text-foreground font-bold" style={{ fontSize: 18 }}>Something went wrong</p>
          <p className="text-muted-foreground mt-2" style={{ fontSize: 13.5, lineHeight: 1.55 }}>
            The page hit an unexpected problem. Your account, cash and shares are safe. Reloading fixes it almost every time.
          </p>
          <div className="flex flex-col sm:flex-row gap-2 justify-center mt-5">
            <button onClick={() => window.location.reload()} className="rounded-xl px-4 py-2.5 font-semibold" style={{ background: 'var(--primary)', color: '#001018', fontSize: 13.5 }}>
              Reload
            </button>
            <button onClick={this.clearAndReload} className="rounded-xl px-4 py-2.5 font-semibold text-foreground" style={{ background: 'var(--muted)', fontSize: 13.5 }}>
              Clear saved data and reload
            </button>
          </div>
        </div>
      </div>
    );
  }
}
