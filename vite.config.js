import { defineConfig } from 'vite';

const addressOrigin = process.env.ALAMAT_DEV_ADDRESS_ORIGIN || 'http://127.0.0.1:8101';
const localData = ['**/.aleph/**', '**/.addresses/**', '**/captures/**'];

export default defineConfig({
  server: {
    watch: { ignored: localData },
    fs: {
      deny: ['.env', '.env.*', '*.{crt,pem,key,p12,pfx,cer,der}', '.npmrc', '.yarnrc.yml', '**/.git/**', ...localData],
    },
    proxy: {
      '^/(api/surveys|survey-evidence)(/|$)': {
        target: addressOrigin,
        changeOrigin: true,
      },
      '^/api/addresses/(saved|saved-entrance)$': {
        target: addressOrigin,
        changeOrigin: true,
      },
      '^/alamat/street-review/[a-z0-9-]{1,80}/photo/[0-9]{1,5}$': {
        target: addressOrigin,
        changeOrigin: true,
      },
    },
  },
});
