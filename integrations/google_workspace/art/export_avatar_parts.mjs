// Writes avatar_parts.json: the website's avatar builder (AIDL-frontend/src/lib/avatar-parts.ts) as ready
// pieces of SVG, so the server can draw the same avatar for the Gmail side panel (addon_avatar.py)
// without running JavaScript. Run it again after avatar-parts.ts changes (Node 24+), from AIDL-backend:
//
//     node integrations/google_workspace/art/export_avatar_parts.mjs ../AIDL-frontend/src/lib/avatar-parts.ts
//
// Colours are left as @skin@, @hair@, @eye@, @outfit@ and @bg@. Before writing, it checks that the pieces
// put together draw exactly what the website draws, for every combination of parts and every colour.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const source = fs.readFileSync(process.argv[2], 'utf8')
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aidl-avatar-'))
const copy = path.join(dir, 'parts.ts')
fs.writeFileSync(copy, source + `
export { shemaghPattern, keffiyehPattern, coveringBack, coveringFront, coveringOver, headAndNeck, hairBack, hairFront,
  facialHairBig, facialHairMouth, eyesAndBrows, eyewear, outfit, CLOTH }`)
const A = await import(pathToFileURL(copy).href)
fs.rmSync(dir, { recursive: true })

const esc = v => String(v).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;')
const node = n => '<' + n.tag + Object.entries(n.attrs || {}).map(([k, v]) => ` ${k}="${esc(v)}"`).join('')
  + '>' + (n.children || []).map(node).join('') + '</' + n.tag + '>'
const svg = l => l.map(node).join('')
const per = (list, fn) => Object.fromEntries(list.map(o => [o.key ?? o, fn(o.key ?? o)]))
const T = { skin: '@skin@', hairColor: '@hair@', eyeColor: '@eye@', outfitColor: '@outfit@', bg: '@bg@' }
const G = ['boy', 'girl']
const cloth = h => (h === 'shemagh' || h === 'keffiyeh' ? 'url(#hair)' : A.CLOTH)
const rename = (p, id) => node(p.def).replaceAll(p.id, id)

// The face's fixed parts (ears, cheeks, nose, mouth) are inline in buildAvatarLayers: cut them out of its output.
const fixed = gender => {
  const cfg = { ...A.DEFAULT_AVATAR, ...T, gender, hairStyle: 'none', eyewear: 'none', facialHair: 'none' }
  let all = svg(A.buildAvatarLayers(cfg))
  const cut = s => { const i = all.indexOf(s); if (i < 0) throw new Error('layout changed'); const a = all.slice(0, i); all = all.slice(i + s.length); return a }
  cut(svg(A.headAndNeck(gender, cfg.faceShape, T.skin)))
  const ears = cut(svg(A.eyesAndBrows(cfg.eyes, gender, T.eyeColor)))
  const end = svg(A.hairFront('none', T.hairColor)) + svg(A.coveringFront('none', T.hairColor, A.CLOTH)) + svg(A.outfit(cfg.outfit, T.outfitColor))
  const rest = cut(end)
  const nose = rest.slice(0, rest.indexOf('</path>') + 7)
  return { ears, nose, mouth: rest.slice(nose.length) }
}
const face = per(G, fixed)

const pieces = {
  head: per(G, g => per(A.FACE_SHAPES, f => svg(A.headAndNeck(g, f, T.skin)))),
  ears: per(G, g => face[g].ears), nose: face.boy.nose, mouth: per(G, g => face[g].mouth),
  eyes: per(G, g => per(A.EYE_STYLES, e => svg(A.eyesAndBrows(e, g, T.eyeColor)))),
  hairBack: per(A.HAIRSTYLES, h => svg(A.hairBack(h, T.hairColor)) + svg(A.coveringBack(h, T.hairColor, cloth(h)))),
  hairFront: per(A.HAIRSTYLES, h => svg(A.hairFront(h, T.hairColor)) + svg(A.coveringFront(h, T.hairColor, cloth(h)))),
  hairOver: per(A.HAIRSTYLES, h => svg(A.coveringOver(h, T.hairColor, cloth(h)))),
  beard: per(A.FACIAL_HAIR_STYLES, f => svg(A.facialHairBig(f, T.hairColor, 'oval').shapes).replace(/url\(#[^)]+\)/g, 'url(#beard)')),
  beardClip: per(A.FACE_SHAPES, s => svg(A.facialHairBig('full-beard', T.hairColor, s).defs).replace(/ id="[^"]+"/, ' id="beard"')),
  moustache: per(A.FACIAL_HAIR_STYLES, f => svg(A.facialHairMouth(f, T.hairColor))),
  eyewear: per(A.EYEWEAR_STYLES, w => svg(A.eyewear(w))),
  outfit: per(A.OUTFIT_STYLES, o => svg(A.outfit(o, T.outfitColor, o === 'keffiyeh-scarf' ? 'url(#scarf)' : undefined))),
  pattern: { shemagh: rename(A.shemaghPattern(), 'hair'), keffiyeh: rename(A.keffiyehPattern(), 'hair'), 'keffiyeh-scarf': rename(A.keffiyehPattern(), 'scarf') },
}

// The same steps as addon_avatar.svg() in Python.
const build = c => {
  const P = pieces
  const defs = (P.beard[c.facialHair] ? P.beardClip[c.faceShape] : '') + (P.pattern[c.hairStyle] || '') + (P.pattern[c.outfit] || '')
  let s = '<rect x="0" y="0" width="200" height="220" fill="@bg@"></rect>' + (defs && `<defs>${defs}</defs>`)
    + P.hairBack[c.hairStyle] + P.head[c.gender][c.faceShape] + P.ears[c.gender] + P.eyes[c.gender][c.eyes] + P.nose
    + P.beard[c.facialHair] + P.mouth[c.gender] + P.moustache[c.facialHair] + P.hairFront[c.hairStyle]
    + P.eyewear[c.eyewear] + P.outfit[c.outfit] + P.hairOver[c.hairStyle]
  for (const k in T) s = s.replaceAll(T[k], c[k])
  return s
}
const plain = s => { // ids are numbered on the website: name them by order of appearance on both sides
  const ids = [...new Set([...s.matchAll(/ id="([^"]+)"/g)].map(m => m[1]))]
  ids.forEach((id, i) => { s = s.replaceAll(`"${id}"`, `"~${i}"`).replaceAll(`#${id})`, `#~${i})`) })
  return s
}
let checked = 0
const check = c => {
  if (plain(build(c)) !== plain(svg(A.buildAvatarLayers(c)))) throw new Error('not the same drawing: ' + JSON.stringify(c))
  checked++
}
const D = A.DEFAULT_AVATAR, k = l => l.map(o => o.key)
for (const gender of G) for (const hairStyle of k(A.HAIRSTYLES)) for (const outfit of k(A.OUTFIT_STYLES))
  for (const facialHair of k(A.FACIAL_HAIR_STYLES)) for (const faceShape of k(A.FACE_SHAPES)) for (const eyes of k(A.EYE_STYLES))
    check({ ...D, gender, hairStyle, outfit, facialHair, faceShape, eyes })
const every = [...new Set([A.SKIN_TONES, A.HAIR_COLORS, A.EYE_COLORS, A.OUTFIT_COLORS, A.BG_COLORS].flat().map(c => c.value))]
for (const v of every) {
  for (const outfit of k(A.OUTFIT_STYLES)) check({ ...D, outfit, outfitColor: v, skin: v, bg: v })
  for (const hairStyle of k(A.HAIRSTYLES)) for (const facialHair of k(A.FACIAL_HAIR_STYLES)) check({ ...D, gender: 'boy', hairStyle, facialHair, hairColor: v, eyeColor: v })
}
for (const eyewear of k(A.EYEWEAR_STYLES)) for (const gender of G) check({ ...D, gender, eyewear })
const presets = [...A.PRESETS, ...A.ARABIC_PRESETS]
presets.forEach(check)

const out = {
  skin: A.SKIN_TONES, outfitColor: A.OUTFIT_COLORS, hairStyle: A.HAIRSTYLES, outfit: A.OUTFIT_STYLES,
  eyewear: A.EYEWEAR_STYLES, facialHair: A.FACIAL_HAIR_STYLES, faceShape: A.FACE_SHAPES, eyes: A.EYE_STYLES,
  colours: every, presets: presets.map(({ name, ...c }) => c), pieces,
}
const file = path.join(path.dirname(fileURLToPath(import.meta.url)), 'avatar_parts.json')
fs.writeFileSync(file, JSON.stringify(out, null, 1) + '\n')
console.log(`${file}: ${presets.length} presets, ${checked} avatars checked`)
