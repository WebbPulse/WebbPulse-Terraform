import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react-swc';
import tailwindcss from '@tailwindcss/vite';

import { themeBootAsset } from './src/theme/bootAsset.ts';

/**
 * Emits the Terraform service discovery document: the module and provider
 * registries and the `tfe.v2` API a `cloud {}` block drives, all on the API
 * host, and `login.v1`, whose relative `authz` Terraform resolves against this
 * host's approve page. Skipped with no API base URL.
 *
 * @param apiBaseUrl - The API base URL.
 * @returns The discovery document plugin.
 */
function terraformDiscovery(apiBaseUrl: string | undefined): Plugin {
  return {
    name: 'terraform-discovery',
    apply: 'build',
    generateBundle() {
      if (!apiBaseUrl) return;
      const origin = apiBaseUrl.replace(/\/api\/v1\/?$/, '');
      this.emitFile({
        type: 'asset',
        fileName: '.well-known/terraform.json',
        source: `${JSON.stringify({
          'login.v1': {
            client: 'terraform-cli',
            grant_types: ['authz_code'],
            authz: '/oauth/authorize',
            token: `${origin}/v1/oauth/token`,
            ports: [10000, 10010],
          },
          'modules.v1': `${origin}/v1/modules/`,
          'providers.v1': `${origin}/v1/providers/`,
          'tfe.v2': `${origin}/api/v2/`,
        })}\n`,
      });
    },
  };
}

/**
 * Serves the theme boot script as a same-origin file and loads it first in
 * `<head>`, so the first frame is painted in the stored theme under a CSP
 * whose `script-src` is `'self'` with no inline scripts allowed.
 *
 * @returns The theme boot script plugin.
 */
function themeBoot(): Plugin {
  const asset = themeBootAsset();
  const path = `/${asset.fileName}`;
  return {
    name: 'theme-boot',
    configureServer(server) {
      server.middlewares.use(path, (_request, response) => {
        response.setHeader('Content-Type', 'text/javascript');
        response.end(asset.source);
      });
    },
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: asset.fileName,
        source: asset.source,
      });
    },
    transformIndexHtml() {
      return [{ tag: 'script', attrs: { src: path }, injectTo: 'head' }];
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'VITE_');
  return {
    plugins: [
      react(),
      tailwindcss(),
      themeBoot(),
      terraformDiscovery(env.VITE_API_BASE_URL),
    ],
    server: {
      port: 5173,
      host: true,
      ...(mode === 'development'
        ? {
            proxy: {
              '/api': {
                target: 'http://localhost:8000',
                changeOrigin: true,
                secure: false,
              },
            },
          }
        : {}),
    },
  };
});
