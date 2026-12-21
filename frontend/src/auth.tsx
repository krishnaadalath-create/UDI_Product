import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, getToken, setToken, setUnauthorizedHandler, type Me } from "./api";

interface AuthState {
  me: Me | null; loading: boolean;
  login: (email: string, password: string) => Promise<void>;
  /** Used by the single-sign-on landing page once it has traded its one-time code for a token. */
  loginWithToken: (token: string) => Promise<void>;
  logout: () => void;
  /** UI hint only - the backend enforces every permission. env=undefined: any scope. */
  can: (permission: string, env?: string) => boolean;
}
const Ctx = createContext<AuthState>(null!);
export const useAuth = () => useContext(Ctx);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [loading, setLoading] = useState(!!getToken());

  const clear = useCallback(() => { setToken(null); setMe(null); }, []);
  // Sign-out ends the session on the SERVER too (the token stops working everywhere), then forgets it locally.
  const logout = useCallback(() => { if (getToken()) api("/auth/logout", { method: "POST" }).catch(() => undefined).finally(clear); else clear(); }, [clear]);
  useEffect(() => { setUnauthorizedHandler(clear); }, [clear]);
  useEffect(() => {
    if (!getToken()) return;
    api<Me>("/me").then(setMe).catch(() => setToken(null)).finally(() => setLoading(false));
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    const r = await api<{ access_token: string }>("/auth/login", { method: "POST", body: { email, password } });
    setToken(r.access_token);
    setMe(await api<Me>("/me"));
  }, []);

  const loginWithToken = useCallback(async (token: string) => { setToken(token); setMe(await api<Me>("/me")); }, []);

  const can = useCallback((p: string, env?: string) => !!me?.permissions.some(
    (x) => x.permission === p && (x.environment === null || env === undefined || x.environment === env)), [me]);

  const value = useMemo(() => ({ me, loading, login, loginWithToken, logout, can }), [me, loading, login, loginWithToken, logout, can]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
