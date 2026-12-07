import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

// 多工作树并行调试：用 VITE_PROXY_TARGET 覆盖 dev server 的后端地址；
// 未设置时保持 127.0.0.1:8000。仅影响 dev 代理，不影响生产构建产物。
const proxyTarget = process.env.VITE_PROXY_TARGET || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: proxyTarget,
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
  },
})
