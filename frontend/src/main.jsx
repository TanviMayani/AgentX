import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { GoogleOAuthProvider } from "@react-oauth/google";
import App from "./App.jsx";
import "./App.css";

const googleClientId = (import.meta.env.VITE_GOOGLE_CLIENT_ID || "").trim();

if (!googleClientId || googleClientId.startsWith("your-google-client-id")) {
  console.warn(
    "VITE_GOOGLE_CLIENT_ID is missing or still set to a placeholder in frontend/.env."
  );
}

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <GoogleOAuthProvider clientId={googleClientId || "placeholder-client-id"}>
      <App />
    </GoogleOAuthProvider>
  </StrictMode>
);
