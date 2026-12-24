import { gzipSync } from 'node:zlib'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 给较大的文本产物另存一份 .gz，服务器直接发送，不用每次现压
const precompress = {
  name: 'precompress',
  apply: 'build',
  generateBundle: {
    order: 'post',
    handler(_, bundle) {
      for (const f of Object.values(bundle)) {
        if (!/^assets\/.*\.(js|css|svg|json)$/.test(f.fileName)) continue
        const body = Buffer.from(f.type === 'chunk' ? f.code : f.source)
        if (body.length > 2048) this.emitFile({ type: 'asset', fileName: f.fileName + '.gz', source: gzipSync(body, { level: 9 }) })
      }
    },
  },
}

export default defineConfig({
  plugins: [vue(), precompress],
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:8080' },
  },
  build: { chunkSizeWarningLimit: 1200 },
})
