import { useState } from "react";
import { GoogleLogin } from "@react-oauth/google";
import {
  GOOGLE_CLIENT_ID,
  authApi,
  extractApiError,
} from "../api/client.js";
import { AssistantIcon } from "./Icons.jsx";

export default function AuthView({ onAuthenticated, externalError = "" }) {
  const [authMode, setAuthMode] = useState("login"); // "login" | "register"
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [isAuthenticating, setIsAuthenticating] = useState(false);
  const [error, setError] = useState(externalError);

  const isPlaceholderClientId =
    !GOOGLE_CLIENT_ID || GOOGLE_CLIENT_ID.startsWith("your-google-client-id");

  const completeAuth = (responseData) => {
    setName("");
    setEmail("");
    setPassword("");
    setError("");
    onAuthenticated(responseData);
  };

  const handleGoogleSuccess = async (credentialResponse) => {
    setError("");
    const credential = credentialResponse?.credential;
    if (!credential) {
      setError("Google did not return an ID token credential.");
      return;
    }

    setIsAuthenticating(true);
    try {
      const data = await authApi.googleLogin(credential);
      completeAuth(data);
    } catch (err) {
      setError(
        extractApiError(
          err,
          "Could not complete sign-in. Make sure the FastAPI backend is running."
        )
      );
    } finally {
      setIsAuthenticating(false);
    }
  };

  const handleManualSubmit = async (event) => {
    event.preventDefault();
    setError("");

    const trimmedName = name.trim();
    const trimmedEmail = email.trim();

    if (authMode === "register" && !trimmedName) {
      setError("Please enter your name.");
      return;
    }
    if (!trimmedEmail || !password) {
      setError("Please enter your email and password.");
      return;
    }

    setIsAuthenticating(true);
    try {
      const data =
        authMode === "register"
          ? await authApi.manualRegister(trimmedName, trimmedEmail, password)
          : await authApi.manualLogin(trimmedEmail, password);
      completeAuth(data);
    } catch (err) {
      setError(
        extractApiError(
          err,
          "Could not complete authentication. Make sure the FastAPI backend is running."
        )
      );
    } finally {
      setIsAuthenticating(false);
    }
  };

  const switchAuthMode = (nextMode) => {
    setAuthMode(nextMode);
    setError("");
    setPassword("");
  };

  const handleGoogleError = () => {
    setError(
      "Google Sign-In failed. Check your Google Client ID and authorized JavaScript origins."
    );
  };

  return (
    <main className="auth-shell">
      <section className="auth-card" aria-live="polite">
        <div className="auth-brand">
          <div className="brand-badge">
            <AssistantIcon size={22} />
          </div>
          <div>
            <span className="brand-name">AgentX</span>
            <p className="brand-tag">Autonomous Computer Operator</p>
          </div>
        </div>

        <h1 className="auth-title">
          {authMode === "register" ? "Create account" : "Sign in"}
        </h1>
        <p className="auth-subtitle">
          {authMode === "register"
            ? "Register with your details or continue with Google."
            : "Sign in with your email & password or continue with Google."}
        </p>

        {isPlaceholderClientId && (
          <div className="alert alert-warning" role="status">
            Set <code>VITE_GOOGLE_CLIENT_ID</code> in{" "}
            <code>frontend/.env</code> before signing in with Google.
          </div>
        )}

        {(error || externalError) && (
          <div className="alert alert-error" role="alert">
            {error || externalError}
          </div>
        )}

        <form className="auth-form" onSubmit={handleManualSubmit}>
          {authMode === "register" && (
            <div className="form-group">
              <label className="form-label" htmlFor="name">
                Name
              </label>
              <input
                id="name"
                type="text"
                className="form-input"
                placeholder="Enter your name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={isAuthenticating}
                required
              />
            </div>
          )}

          <div className="form-group">
            <label className="form-label" htmlFor="email">
              Email
            </label>
            <input
              id="email"
              type="email"
              className="form-input"
              placeholder="Enter your email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={isAuthenticating}
              required
            />
          </div>

          <div className="form-group">
            <label className="form-label" htmlFor="password">
              Password
            </label>
            <input
              id="password"
              type="password"
              className="form-input"
              placeholder={
                authMode === "register"
                  ? "At least 6 characters"
                  : "Enter your password"
              }
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={isAuthenticating}
              minLength={authMode === "register" ? 6 : undefined}
              required
            />
          </div>

          <button
            type="submit"
            className="primary-button full-width"
            disabled={isAuthenticating}
          >
            {isAuthenticating
              ? "Please wait..."
              : authMode === "register"
                ? "Create account"
                : "Sign in"}
          </button>
        </form>

        <div className="divider">
          <span>or</span>
        </div>

        <div className="google-button-container">
          {!isAuthenticating && (
            <GoogleLogin
              onSuccess={handleGoogleSuccess}
              onError={handleGoogleError}
              theme="filled_black"
              size="large"
              text="signin_with"
              shape="rectangular"
            />
          )}
        </div>

        <p className="mode-switch">
          {authMode === "register" ? (
            <>
              Already have an account?{" "}
              <button
                type="button"
                className="link-button"
                onClick={() => switchAuthMode("login")}
              >
                Sign in
              </button>
            </>
          ) : (
            <>
              Don&apos;t have an account?{" "}
              <button
                type="button"
                className="link-button"
                onClick={() => switchAuthMode("register")}
              >
                Create account
              </button>
            </>
          )}
        </p>
      </section>
    </main>
  );
}
