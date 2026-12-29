import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { buildInfo } from './buildInfo.ts'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), buildInfo()],
  server: { proxy: { '/api': 'http://127.0.0.1:8787' } },
})
