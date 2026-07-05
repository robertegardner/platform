import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Served under https://wxr.rg2.io/react/ ; built output goes straight into the
// module's web root so the terraform web-dir push ships it.
export default defineConfig({
  base: "/react/",
  plugins: [react()],
  build: { outDir: "../web/react", emptyOutDir: true },
});
