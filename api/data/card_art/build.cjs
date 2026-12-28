// Draws source.json (the SVG drawings of the approved card design) as the PNGs card_art.py uses.
// Only needed after changing source.json; the server never runs it. Needs Google Chrome and Playwright:
//   NODE_PATH=<aidl-frontend>/node_modules node api/data/card_art/build.cjs
const { chromium } = require('playwright')
const { readFileSync, mkdirSync } = require('fs')
const src = JSON.parse(readFileSync(`${__dirname}/source.json`, 'utf8'))
const font = readFileSync(`${__dirname}/../fonts/Bungee-Regular.ttf`).toString('base64')
const LAMPS = { red: '#e23a2e', amber: '#ffb000', green: '#2ec866' }

;(async () => {
  const browser = await chromium.launch({ channel: 'chrome' })
  const page = await browser.newPage({ viewport: { width: 1500, height: 600 } })
  const draw = async (name, html, w, h) => {
    await page.setContent(`<style>@font-face{font-family:Bungee;src:url(data:font/ttf;base64,${font})}*{margin:0}
      #z{width:${w}px;height:${h}px;overflow:hidden}svg{display:block}</style><div id="z">${html}</div>`)
    await page.evaluate(() => document.fonts.load('20px Bungee'))
    await page.locator('#z').screenshot({ path: `${__dirname}/${name}.png`, omitBackground: true })
  }
  const svg = (box, w, h, body, attrs = '') =>
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${box}" width="${w}" height="${h}" ${attrs}>${body}</svg>`
  for (const dir of ['icon', 'sign', 'scene', 'lamp']) mkdirSync(`${__dirname}/${dir}`, { recursive: true })
  const line = 'fill="none" stroke="#000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
  for (const [k, body] of Object.entries(src.icons)) await draw(`icon/${k}`, svg('0 0 24 24', 240, 240, body, line), 240, 240)
  for (const [k, body] of Object.entries({ ...src.signs, ...src.rules })) await draw(`sign/${k}`, svg('0 0 60 60', 240, 240, body), 240, 240)
  for (const [i, body] of src.scenes.entries()) await draw(`scene/${i}`, svg('0 0 600 170', 1440, 408, body), 1440, 408)
  for (const [k, body] of Object.entries(src.vehicles)) await draw(`scene/${k}`, svg('-5 -5 165 80', 396, 192, body), 396, 192)
  for (const [k, c] of Object.entries(LAMPS)) {
    // the lens in the middle of a 120 x 120 box, with its hood and glow, at 2.5x
    await draw(`lamp/${k}`, `<style>i{position:absolute;left:29px;top:29px;width:62px;height:62px;border-radius:50%;
      background:radial-gradient(circle at 35% 30%,#fff9 0 8%,#fff0 46%),${c};box-shadow:0 0 0 4px #000,0 0 20px 2px ${c}}
      i::before{content:"";position:absolute;inset:-9px -9px 50%;border:6px solid #000;border-bottom:0;border-radius:40px 40px 0 0}
      </style><div style="zoom:2.5;position:relative;width:120px;height:120px"><i></i></div>`, 300, 300)
  }
  await browser.close()
})()
