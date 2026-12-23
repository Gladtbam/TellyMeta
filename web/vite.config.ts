import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  // 与 main.py 中的挂载路径一致
  base: '/webapp/',
  plugins: [vue()],
  resolve: { alias: { '@': '/src' } },
  build: {
    // 覆盖 Telegram 仍支持的较旧系统 WebView
    target: ['es2020', 'chrome87', 'safari14.1'],
  },
  server: {
    proxy: { '/api': 'http://127.0.0.1:5080' },
  },
})
