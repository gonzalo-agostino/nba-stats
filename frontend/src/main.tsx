import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import App from "./App";
import { PwaUpdateNotice } from "./components/PwaUpdateNotice";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
    <PwaUpdateNotice />
  </StrictMode>
);
