import { relative, resolve, sep } from 'node:path';
import { defineConfig } from 'vite';
import { loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

const projectCacheRoot = resolve('.cache/MalodyVMetrics');
const projectCacheRootAbsolute = resolve(projectCacheRoot);

function resolveProjectCachePath(candidate: string | undefined, fallback: string) {
  if (!candidate) return fallback;
  const candidateAbsolute = resolve(candidate);
  const relativePath = relative(projectCacheRootAbsolute, candidateAbsolute);
  const isInsideProjectCache =
    relativePath === '' ||
    (relativePath !== '..' && !relativePath.startsWith(`..${sep}`) && !relativePath.includes(`${sep}..${sep}`));
  return isInsideProjectCache ? candidateAbsolute : fallback;
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'MVM_');
  const runtime = globalThis as typeof globalThis & {
    process?: { env?: Record<string, string | undefined> };
  };
  const processEnv = runtime.process?.env ?? {};
  const frontendDist = resolveProjectCachePath(
    processEnv.MVM_FRONTEND_DIST || env.MVM_FRONTEND_DIST,
    `${projectCacheRoot}/frontend-dist`,
  );
  const viteCache = resolveProjectCachePath(
    processEnv.MVM_VITE_CACHE_DIR || env.MVM_VITE_CACHE_DIR,
    `${projectCacheRoot}/cache/vite`,
  );
  return {
    plugins: [react()],
    cacheDir: viteCache,
    server: {
      host: '127.0.0.1',
      port: 5173,
      strictPort: true,
      proxy: {
        '/api': {
          target: env.MVM_API_PROXY_TARGET || 'http://127.0.0.1:8010',
          changeOrigin: true,
        },
      },
    },
    preview: {
      host: '127.0.0.1',
      port: 4173,
      strictPort: true,
    },
    build: {
      outDir: frontendDist,
      emptyOutDir: true,
      rollupOptions: {
        output: {
          manualChunks(id) {
            if (id.includes('/node_modules/zrender/')) return 'zrender';
            if (id.includes('/node_modules/echarts/')) return 'echarts';
          },
        },
      },
    },
  };
});
