import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Button } from "@nous-research/ui/ui/components/button";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import { H2 } from "@nous-research/ui/ui/components/typography/h2";
import {
  Tabs,
  TabsList,
  TabsTrigger,
} from "@nous-research/ui/ui/components/tabs";
import { api, HERMES_BASE_PATH, type AuthProviderInfo } from "@/lib/api";

function readNextPath(): string {
  const fromQuery = new URLSearchParams(window.location.search).get("next");
  if (fromQuery) return fromQuery;
  try {
    return sessionStorage.getItem("hermes.lastLocation") || "/";
  } catch {
    return "/";
  }
}

function oauthLoginUrl(provider: string): string {
  const params = new URLSearchParams({ provider });
  const next = readNextPath();
  if (next) params.set("next", next);
  return `${HERMES_BASE_PATH}/auth/login?${params.toString()}`;
}

function PasswordLoginForm({
  provider,
  onSuccess,
}: {
  provider: AuthProviderInfo;
  onSuccess: (next: string) => void;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      const next = await api.passwordLogin({
        provider: provider.name,
        username,
        password,
        next: readNextPath(),
      });
      onSuccess(next || "/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <form className="flex flex-col gap-4" onSubmit={(e) => void onSubmit(e)}>
      <label className="flex flex-col gap-1 text-sm">
        Username
        <input
          className="rounded border border-current/20 bg-background px-3 py-2"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          autoComplete="username"
          required
        />
      </label>
      <label className="flex flex-col gap-1 text-sm">
        Password
        <input
          className="rounded border border-current/20 bg-background px-3 py-2"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          autoComplete="current-password"
          required
        />
      </label>
      {error ? (
        <p className="text-sm text-red-400" role="alert">
          {error}
        </p>
      ) : null}
      <Button type="submit" disabled={loading}>
        {loading ? "Signing in…" : "Sign in"}
      </Button>
    </form>
  );
}

function OAuthLoginPanel({ provider }: { provider: AuthProviderInfo }) {
  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-muted-foreground">
        Continue with {provider.display_name}. You will be redirected to
        complete sign-in.
      </p>
      <Button
        type="button"
        onClick={() => {
          window.location.assign(oauthLoginUrl(provider.name));
        }}
      >
        Sign in with {provider.display_name}
      </Button>
    </div>
  );
}

export default function LoginPage() {
  const navigate = useNavigate();
  const [providers, setProviders] = useState<AuthProviderInfo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    api
      .getAuthProviders()
      .then((data) => {
        if (!cancelled) setProviders(data.providers);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setLoadError(
            err instanceof Error ? err.message : "Failed to load sign-in options",
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const passwordProviders = useMemo(
    () => providers?.filter((p) => p.supports_password) ?? [],
    [providers],
  );
  const oauthProviders = useMemo(
    () => providers?.filter((p) => !p.supports_password) ?? [],
    [providers],
  );
  const loginMethods = useMemo(
    () => [...passwordProviders, ...oauthProviders],
    [passwordProviders, oauthProviders],
  );
  const showTabs = loginMethods.length > 1;
  const defaultTab = loginMethods[0]?.name ?? "";
  const showRegisterLink = passwordProviders.some(
    (p) => p.name === "local_accounts",
  );

  function handleSuccess(next: string) {
    navigate(next, { replace: true });
  }

  function renderMethod(provider: AuthProviderInfo) {
    if (provider.supports_password) {
      return (
        <PasswordLoginForm provider={provider} onSuccess={handleSuccess} />
      );
    }
    return <OAuthLoginPanel provider={provider} />;
  }

  return (
    <div className="mx-auto flex w-full max-w-md flex-col gap-6 py-12">
      <div>
        <H2>Sign in</H2>
        {!showTabs && loginMethods[0] ? (
          <p className="text-muted-foreground">
            {loginMethods[0].supports_password
              ? `Sign in with ${loginMethods[0].display_name}.`
              : `Use ${loginMethods[0].display_name} to access this dashboard.`}
          </p>
        ) : showTabs ? (
          <p className="text-muted-foreground">
            Choose how you want to sign in.
          </p>
        ) : null}
      </div>

      {loadError ? (
        <p className="text-sm text-red-400" role="alert">
          {loadError}
        </p>
      ) : providers === null ? (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <Spinner />
          Loading sign-in options…
        </div>
      ) : loginMethods.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          No sign-in providers are configured for this dashboard.
        </p>
      ) : showTabs ? (
        <Tabs defaultValue={defaultTab}>
          {(active, setActive) => (
            <>
              <TabsList>
                {loginMethods.map((provider) => (
                  <TabsTrigger
                    key={provider.name}
                    value={provider.name}
                    active={active === provider.name}
                    onClick={() => setActive(provider.name)}
                  >
                    {provider.display_name}
                  </TabsTrigger>
                ))}
              </TabsList>
              {loginMethods.map((provider) =>
                active === provider.name ? (
                  <div key={provider.name}>{renderMethod(provider)}</div>
                ) : null,
              )}
            </>
          )}
        </Tabs>
      ) : (
        renderMethod(loginMethods[0])
      )}

      {showRegisterLink ? (
        <p className="text-sm text-muted-foreground">
          No account?{" "}
          <Link to="/user/register" className="text-midground underline">
            Register
          </Link>
        </p>
      ) : null}
    </div>
  );
}
