import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/app.css";
import "./styles/office.css";
import { App } from "./App";
import { ConnectionAuthorization } from "./components/ConnectionAuthorization";
import { CommunityInstall } from "./components/CommunityInstall";

const authorization = new URLSearchParams(window.location.search).get("authorize");
const communityInstall = new URLSearchParams(window.location.search).get("community") === "install";
const installTicket = new URLSearchParams(window.location.hash.slice(1)).get("ticket") || "";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {authorization ? <ConnectionAuthorization taskId={authorization} />
      : communityInstall ? <CommunityInstall ticket={installTicket} /> : <App />}
  </StrictMode>,
);
