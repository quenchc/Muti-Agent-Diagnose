import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const apiUrl = process.env.CXO_API_URL ?? 'http://127.0.0.1:8000';

export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    proxy: {
      '/health': apiUrl,
      '/api': { target: apiUrl, changeOrigin: false },
    },
  },
});
