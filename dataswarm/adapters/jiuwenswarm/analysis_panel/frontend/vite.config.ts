import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: './',
  build: {
    outDir: '../plugin/assets',
    emptyOutDir: true,
    sourcemap: false,
  },
});
