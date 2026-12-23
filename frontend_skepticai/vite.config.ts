import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import path from 'path';
import {defineConfig} from 'vite';

export default defineConfig(() => {
  const disableHmr = process.env.DISABLE_HMR === 'true';

  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        '@': path.resolve(__dirname, '.'),
      },
    },
    server: {
      // Pin HMR host/port so backgrounded tabs don't drop WS and trigger full page reloads
      hmr: disableHmr
        ? false
        : {
            host: 'localhost',
            clientPort: 3000,
          },
      watch: disableHmr
        ? null
        : {
            ignored: [
              '**/node_modules/**',
              '**/dist/**',
              '**/*.log',
              '**/*.bak',
              '**/.git/**',
            ],
          },
    },
  };
});
