import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/app.css";
import { App } from "./App";
import { ConnectionAuthorization } from "./components/ConnectionAuthorization";

const authorization = new URLSearchParams(window.location.search).get("authorize");

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {authorization ? <ConnectionAuthorization taskId={authorization} /> : <App />}
  </StrictMode>,
);
