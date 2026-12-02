import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import "./styles/globals.css";
import { applyStoredThemeEarly } from "./lib/theme";
import { hydratePrefs } from "./lib/persist";

// Paint with whatever localStorage holds right away, then let the on-disk
// prefs (the durable copy -- see lib/persist.ts) correct it before React
// reads any preference. The window starts hidden, so the user never sees
// the interim theme.
applyStoredThemeEarly();

hydratePrefs().finally(() => {
  applyStoredThemeEarly();
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
});
