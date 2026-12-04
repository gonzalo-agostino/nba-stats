// Bundle the real components into a synthetic browser harness, without changing the app.
import { build } from '../frontend/node_modules/esbuild/lib/main.js';
import { resolve } from 'node:path';
const out = process.argv[2];
await build({
  stdin: { contents: `
import React from 'react';
import { createRoot } from 'react-dom/client';
import { ParlayBuilderModal } from '@/components/ParlayBuilderModal';
import { PwaUpdateNotice } from '@/components/PwaUpdateNotice';
createRoot(document.getElementById('root')).render(<><PwaUpdateNotice/><ParlayBuilderModal lockedPickIds={[]} onToggleLock={()=>{}} onClearLocks={()=>{}} onClose={()=>{}} /></>);
`, resolveDir: resolve('frontend'), loader: 'tsx' },
  bundle: true, outfile: resolve(out, 'harness.js'), jsx: 'automatic',
  alias: { '@': resolve('frontend/src') },
  define: { 'import.meta.env.PROD': 'true', 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('http://127.0.0.1:4193') },
});
