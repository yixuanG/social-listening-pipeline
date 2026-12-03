import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

// 打成一个自带全部内容的HTML：WorkBuddy面板不许再从外面加载脚本和样式
export default defineConfig({
  plugins: [react(), tailwindcss(), viteSingleFile()],
  build: {
    outDir: fileURLToPath(new URL("../src/social_listening_pipeline/ui", import.meta.url)),
    emptyOutDir: true,
    chunkSizeWarningLimit: 2000,
  },
  server: {
    // npm run dev 时，接口转给另开的 cpipe ui --no-open
    proxy: { "/api": "http://127.0.0.1:8765" },
  },
});
