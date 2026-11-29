// Read only the pinned source supplied by Python. Use the owner's existing
// trusted build of the fixed Nexus commit; do not build or start Nexus here.
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const root = process.argv[2];
if (!root || process.argv.length !== 3) throw new Error('Nexus root required');
const { filePath, source, maxChunkChars } = JSON.parse(readFileSync(0, 'utf8'));
if (typeof filePath !== 'string' || typeof source !== 'string' || maxChunkChars !== 1000) {
  throw new Error('invalid regeneration input');
}
const { Chunker } = await import(pathToFileURL(resolve(root, 'dist/indexer/chunker.js')).href);
const { TypeScriptLanguagePlugin } = await import(pathToFileURL(resolve(root, 'dist/plugins/languages/typescript.js')).href);
const plugin = new TypeScriptLanguagePlugin();
if (!plugin.supports(filePath)) throw new Error('unsupported import language');
const chunker = new Chunker({ getLanguagePlugin: () => plugin }, { maxChunkChars });
const chunks = await chunker.chunkFiles([{ filePath, language: 'typescript', content: source }]);
process.stdout.write(JSON.stringify(chunks.filter(c => c.symbolKind === 'import' && c.symbolName === 'imports').map(c => c.content)));
