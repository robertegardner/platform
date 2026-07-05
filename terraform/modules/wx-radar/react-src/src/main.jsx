import React from "react";
import { createRoot } from "react-dom/client";
import "leaflet/dist/leaflet.css";
import "../../web/shared/design.css";      // bundle the shared design system
import App from "./App.jsx";

createRoot(document.getElementById("root")).render(<App />);
