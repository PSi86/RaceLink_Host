import { defineConfig, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { createHash } from 'node:crypto'
import { readdirSync, readFileSync } from 'node:fs'
import { fileURLToPath, URL } from 'node:url'

const FLASK_TARGET = process.env.RACELINK_FLASK_URL || 'http://127.0.0.1:5000'

// Vite serves the SPA for Flask. The blueprint reads
// ``racelink/static/dist/index.html`` and renders it through Jinja so the
// ``rl_base_path`` placeholder still works (see § 3 of the migration spec).
//
// ``base`` is hard-coded to the URL where Flask serves the bundle's hashed
// assets (``{url_prefix}/static/dist/...``). The PoC assumes the default
// ``url_prefix=/racelink`` — operators with a custom prefix re-build with
// ``RACELINK_BUNDLE_BASE=/their-prefix/static/dist/``. Phase 2 swaps this
// for a runtime-resolved manifest read.
//
// The dev proxy mirrors the production routing: every API + SSE call under
// /racelink/api/ hits Flask. ``configure: ws=false`` keeps Vite from
// buffering ``text/event-stream`` (the SSE wire-format relies on the chunks
// not being held back).
const BUNDLE_BASE = process.env.RACELINK_BUNDLE_BASE || '/racelink/static/dist/'

// A release ships the committed bundle as it is. ``sources.sha256`` beside it says
// what it was built from; ``tests/test_page_is_built.py`` computes the same and
// fails when the sources have changed since.
function sourcesChecksum(): string {
  const root = fileURLToPath(new URL('.', import.meta.url))
  const files = ['index.html', 'package-lock.json', 'tsconfig.json', 'vite.config.ts']
  for (const folder of ['public', 'src']) {
    for (const entry of readdirSync(root + folder, { recursive: true, withFileTypes: true })) {
      if (entry.isFile() && !entry.name.endsWith('.test.ts')) {
        files.push(`${entry.parentPath}/${entry.name}`.slice(root.length).replaceAll('\\', '/'))
      }
    }
  }
  const hash = createHash('sha256')
  for (const file of files.sort()) {
    // Git may check out the same file with other line endings.
    const content = readFileSync(root + file).toString('latin1').replaceAll('\r\n', '\n')
    hash.update(`${file}\0`).update(content, 'latin1').update('\0')
  }
  return hash.digest('hex')
}

const writeSourcesChecksum: Plugin = {
  name: 'racelink-sources-checksum',
  apply: 'build',
  generateBundle() {
    this.emitFile({ type: 'asset', fileName: 'sources.sha256', source: `${sourcesChecksum()}\n` })
  },
}

export default defineConfig({
  plugins: [vue(), tailwindcss(), writeSourcesChecksum],
  base: BUNDLE_BASE,
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    outDir: '../racelink/static/dist',
    emptyOutDir: true,
    assetsDir: 'assets',
    sourcemap: true,
    manifest: true,
    rollupOptions: {
      input: fileURLToPath(new URL('./index.html', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    strictPort: false,
    proxy: {
      '/racelink/api': {
        target: FLASK_TARGET,
        changeOrigin: false,
        ws: false,
        // Don't buffer SSE.
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyRes) => {
            const ctype = String(proxyRes.headers['content-type'] || '')
            if (ctype.includes('text/event-stream')) {
              proxyRes.headers['cache-control'] = 'no-cache'
              proxyRes.headers['x-accel-buffering'] = 'no'
            }
          })
        },
      },
    },
  },
})
