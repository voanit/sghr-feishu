var _a, _b;
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";
// 私有化场景下,前端最终走 nginx 反代,API 同域;开发态用 proxy 转发到后端容器。
export default defineConfig({
    plugins: [react(), tailwindcss()],
    resolve: {
        alias: {
            "@": path.resolve(__dirname, "./src"),
        },
    },
    server: {
        host: "0.0.0.0",
        port: 6688,
        proxy: {
            "/api/feishu-recruitment": {
                target: (_a = process.env.VITE_FEISHU_API_PROXY) !== null && _a !== void 0 ? _a : "http://127.0.0.1:8791",
            },
            "/api": {
                target: (_b = process.env.VITE_API_PROXY) !== null && _b !== void 0 ? _b : "http://backend:8000",
                changeOrigin: true,
            },
        },
    },
});
