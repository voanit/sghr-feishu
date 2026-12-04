import React from "react";
import ReactDOM from "react-dom/client";
import { RouterProvider } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./index.css";
import { isFeishuRecruitment, router } from "./router";
import { AuthProvider } from "./lib/auth";
import { ConfirmProvider } from "./components/ui/confirm";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      staleTime: 30_000,
      refetchOnWindowFocus: false,
    },
  },
});

const app = (
  <ConfirmProvider>
    <RouterProvider router={router} />
  </ConfirmProvider>
);

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      {/* 飞书模式凭本站 Cookie 登录，旧 JWT 的会话校验不能干预飞书回跳。 */}
      {isFeishuRecruitment ? app : <AuthProvider>{app}</AuthProvider>}
    </QueryClientProvider>
  </React.StrictMode>,
);
