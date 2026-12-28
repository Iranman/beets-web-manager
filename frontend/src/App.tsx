import CssBaseline from '@mui/material/CssBaseline';
import { ThemeProvider } from '@mui/material/styles';
import { useEffect, useState } from 'react';
import { BrowserRouter, Navigate, Route, Routes, useSearchParams } from 'react-router';
import { getAuthMe, logout } from './api/client';
import FirstRunSetup from './components/FirstRunSetup';
import Shell from './components/layout/Shell';
import Config from './views/Config';
import Import from './views/Import';
import Jobs from './views/Jobs';
import Library from './views/Library';
import Login from './views/Login';
import Submissions from './views/Submissions';
import System from './views/System';
import { theme } from './theme';

interface AppRoutesProps {
  authenticated: boolean;
  setupComplete: boolean;
  firstRunRequired: boolean;
  username?: string;
  onLogout?: () => void;
  onLoginSuccess?: () => void;
}

/** Library Changes, Missing IDs and Playlists moved into the Workbench (/import); old links keep
 * their query (Library Changes' ?tx=, Playlists' ?playlist=) and land on the matching Workbench tab. */
function WorkbenchRedirect({ tab }: { tab: 'changes' | 'missing-ids' | 'playlists' }) {
  const [params] = useSearchParams();
  const next = new URLSearchParams(params);
  next.set('tab', tab);
  return <Navigate to={`/import?${next.toString()}`} replace />;
}

/** Jobs' Playlist Review Rows drawer moved into Workbench > Playlists (Failed/Review). */
function JobsRoute() {
  const [params] = useSearchParams();
  if (params.get('tab') !== 'playlist-repair') return <Jobs />;
  const playlist = params.get('playlist');
  return <Navigate to={`/import?tab=playlists${playlist ? `&playlist=${encodeURIComponent(playlist)}` : ''}&view=repair`} replace />;
}

/** The Clean page moved to Jobs; old links keep naming their panel with ?tab=. */
function CleanRedirect() {
  const [params] = useSearchParams();
  const tab = params.get('tab');
  return <Navigate to={tab ? `/jobs?tab=${encodeURIComponent(tab)}` : '/jobs'} replace />;
}

export function AppRoutes({
  authenticated,
  setupComplete,
  firstRunRequired,
  username,
  onLogout,
  onLoginSuccess,
}: AppRoutesProps) {
  return (
    <Routes>
      <Route
        path="login"
        element={
          firstRunRequired ? (
            <Navigate to="/setup" replace />
          ) : authenticated ? (
            <Navigate to={setupComplete ? "/library" : "/setup"} replace />
          ) : (
            <Login onSuccess={onLoginSuccess} />
          )
        }
      />
      <Route
        path="setup"
        element={
          setupComplete ? (
            authenticated ? <Navigate to="/system" replace /> : <Navigate to="/login" replace />
          ) : firstRunRequired || authenticated ? (
            <FirstRunSetup />
          ) : (
            <Navigate to="/login" replace />
          )
        }
      />
      <Route
        element={
          !setupComplete ? (
            <Navigate to={firstRunRequired || authenticated ? "/setup" : "/login"} replace />
          ) : authenticated ? (
            <Shell username={username} onLogout={onLogout} />
          ) : (
            <Navigate to="/login" replace />
          )
        }
      >
        <Route index element={<Navigate to="/library" replace />} />
        <Route path="library" element={<Library />} />
        <Route path="library/missing-ids" element={<WorkbenchRedirect tab="missing-ids" />} />
        <Route path="changes" element={<WorkbenchRedirect tab="changes" />} />
        <Route path="import" element={<Import />} />
        <Route path="clean" element={<CleanRedirect />} />
        <Route path="playlists" element={<WorkbenchRedirect tab="playlists" />} />
        <Route path="jobs" element={<JobsRoute />} />
        <Route path="config" element={<Config />} />
        <Route path="system" element={<System />} />
        <Route path="submissions" element={<Submissions />} />
      </Route>
      <Route
        path="*"
        element={
          <Navigate
            to={!setupComplete ? (firstRunRequired || authenticated ? '/setup' : '/login') : authenticated ? '/library' : '/login'}
            replace
          />
        }
      />
    </Routes>
  );
}

export default function App() {
  const [setupComplete, setSetupComplete] = useState<boolean | null>(null);
  const [firstRunRequired, setFirstRunRequired] = useState<boolean | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [username, setUsername] = useState<string>('admin');

  const checkAuth = () => {
    getAuthMe()
      .then((data) => {
        setFirstRunRequired(data.first_run_required === true);
        setSetupComplete(data.setup_complete === true && data.first_run_required !== true);
        setAuthenticated(data.authenticated === true);
        if (data.username) setUsername(data.username);
      })
      .catch(() => {
        // Fallback if network or early error
        setFirstRunRequired(true);
        setSetupComplete(false);
        setAuthenticated(false);
      });
  };

  useEffect(() => {
    checkAuth();
  }, []);

  const handleLogout = async () => {
    try {
      await logout();
    } catch {
      // Ignore
    }
    setAuthenticated(false);
  };

  if (setupComplete === null || firstRunRequired === null || authenticated === null) {
    return (
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <div className="flex min-h-screen items-center justify-center bg-graphite-950 text-zinc-400">
          <div className="text-sm font-semibold motion-safe:animate-pulse">Loading Beets Web Manager…</div>
        </div>
      </ThemeProvider>
    );
  }

  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <BrowserRouter>
        <AppRoutes
          authenticated={authenticated}
          setupComplete={setupComplete}
          firstRunRequired={firstRunRequired}
          username={username}
          onLogout={handleLogout}
          onLoginSuccess={checkAuth}
        />
      </BrowserRouter>
    </ThemeProvider>
  );
}
