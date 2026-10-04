// Drives the real /capture page in jsdom: the in-app camera (shutter -> retake / add another part / done),
// the saved-this-visit list with live duplicate verdicts, and the gallery fallback.
// Usage: node capture_flow.js <path-to-rendered-capture.html>   (run by tests/test_frontend.py)
const fs = require('fs');
const { JSDOM } = require('jsdom');

const sleep = ms => new Promise(r => setTimeout(r, ms));
let failures = 0;
function check(name, cond, extra) {
  console.log((cond ? 'PASS ' : 'FAIL ') + name + (cond ? '' : '  -> ' + (extra || '')));
  if (!cond) failures++;
}

const HTML = fs.readFileSync(process.argv[2], 'utf-8');

async function boot(opts = {}) {
  const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true, url: 'http://localhost/capture' });
  const w = dom.window;
  const env = { w, d: w.document, submissions: [], statusCalls: 0, constraints: [], tracks: [], getUserMediaCalls: 0,
                confirmAnswer: true, confirms: [], shotBytes: 0, nextShotSame: null, statuses: opts.statuses || [], submitFail: 0 };

  // ---- fake browser APIs --------------------------------------------------------------------------------------------
  w.createImageBitmap = async () => ({ width: 900, height: 1600, close() {} });
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} });
  w.HTMLCanvasElement.prototype.toBlob = function (cb) {
    // each shot has different bytes unless the test asks for the same image again
    const seed = env.nextShotSame !== null ? env.nextShotSame : ++env.shotBytes;
    cb(new w.Blob([new Uint8Array(3000).fill(seed % 250 + 1)], { type: 'image/jpeg' }));
  };
  Object.defineProperty(w.HTMLVideoElement.prototype, 'videoWidth', { get: () => 1200 });
  Object.defineProperty(w.HTMLVideoElement.prototype, 'videoHeight', { get: () => 1600 });
  w.HTMLMediaElement.prototype.play = async () => {};
  w.URL.createObjectURL = () => 'blob:fake-' + Math.random();
  w.URL.revokeObjectURL = () => {};
  w.scrollTo = () => {};
  w.confirm = msg => { env.confirms.push(msg); return env.confirmAnswer; };

  const makeStream = () => {
    const track = { stopped: false, getCapabilities: () => ({ torch: true }), applyConstraints: async () => {}, stop() { this.stopped = true; } };
    env.tracks.push(track);
    return { getVideoTracks: () => [track], getTracks: () => [track] };
  };
  if (opts.noCamera) {
    Object.defineProperty(w.navigator, 'mediaDevices', { value: undefined, configurable: true });
  } else {
    Object.defineProperty(w.navigator, 'mediaDevices', { configurable: true, value: {
      getUserMedia: async constraints => {
        env.getUserMediaCalls++; env.constraints.push(constraints);
        if (opts.denied) { const e = new Error('denied'); e.name = 'NotAllowedError'; throw e; }
        return makeStream();
      } } });
  }
  w.fetch = async (url, o) => {
    if (url.includes('/capture/submit')) {
      if (env.submitFail > 0) { env.submitFail--; return { ok: false, status: 500, json: async () => ({ success: false, error: 'Upload failed' }) }; }
      env.submissions.push(o.body);
      const n = env.submissions.length;
      return { ok: true, status: 200, json: async () => ({ success: true, scan_id: 'scan' + n, status_url: '/scans/scan' + n + '/status' }) };
    }
    if (url.includes('/scans/')) {
      env.statusCalls++;
      const s = env.statuses[Math.min(env.statusCalls - 1, env.statuses.length - 1)];
      return { ok: true, status: 200, json: async () => s || { success: true, status: 'processing', quick_status: 'pending', dup_status: 'unknown', matches: [], merchant: null, amount: null, date: null } };
    }
    throw new Error('unexpected fetch ' + url);
  };

  // the page script runs after the fake APIs exist
  for (const s of Array.from(w.document.querySelectorAll('script'))) {
    if (!s.src && s.textContent.includes('MAX_PHOTOS')) w.eval(s.textContent);
  }
  env.$ = id => w.document.getElementById(id);
  env.shoot = async () => { env.$('camShutter').click(); await sleep(120); };
  env.open = async () => { env.$('cameraBtn').click(); await sleep(120); };
  env.visible = id => !env.$(id).hidden;
  return env;
}

(async () => {
  // ---- availability -------------------------------------------------------------------------------------------------------
  console.log('\n== camera availability');
  let e = await boot({ noCamera: true });
  check('without camera support the button is disabled and the fallback is explained',
        e.$('cameraBtn').disabled && !e.$('cameraUnavailable').classList.contains('d-none'));
  e.w.close();

  e = await boot();
  check('with camera support the button is enabled and the explanation is hidden',
        !e.$('cameraBtn').disabled && e.$('cameraUnavailable').classList.contains('d-none'));
  check('overlay and old result screen: overlay hidden to start', e.$('camOverlay').hidden);

  // ---- open, shoot, retake -------------------------------------------------------------------------------------------------
  console.log('\n== open the camera, take a photo, retake');
  await e.open();
  check('camera opens full screen on the live view', e.visible('camOverlay') && e.visible('camLive') && !e.visible('camReview'));
  check('asks for the rear camera at high resolution',
        e.constraints[0].video.facingMode.ideal === 'environment' && e.constraints[0].video.width.ideal >= 3000);
  check('part counter starts at Part 1', e.$('camPart').textContent === 'Part 1');
  check('light button shown when the camera has a torch', !e.$('camTorch').hidden);

  await e.shoot();
  check('after the shutter it asks: retake / add another part / done',
        e.visible('camReview') && !e.visible('camLive') && e.visible('camShot') && !e.visible('camVideo'));
  check('the three choices are all there', ['camRetake', 'camAdd', 'camDone'].every(id => !e.$(id).disabled));
  check('camera stays running while you decide', e.tracks.length === 1 && !e.tracks[0].stopped);

  e.$('camRetake').click(); await sleep(50);
  check('Retake goes straight back to the live view, nothing kept',
        e.visible('camLive') && !e.visible('camReview') && e.$('camPart').textContent === 'Part 1');
  check('Retake did not reopen the camera', e.getUserMediaCalls === 1);

  // ---- add another part, then done ----------------------------------------------------------------------------------------------
  console.log('\n== a long receipt in two parts');
  await e.shoot();
  e.$('camAdd').click(); await sleep(50);
  check('Add another part returns to the live view, camera still open', e.visible('camLive') && !e.$('camOverlay').hidden);
  check('counter moves on to Part 2', e.$('camPart').textContent.startsWith('Part 2'), e.$('camPart').textContent);
  await e.shoot();
  e.$('camDone').click(); await sleep(250);
  check('Done sends both parts as ONE receipt, in order', e.submissions.length === 1 && e.submissions[0].getAll('photos').length === 2);
  check('auto-crop choice is sent', e.submissions[0].get('autocrop') === '1');
  check('camera closes and is released', e.$('camOverlay').hidden && e.tracks[0].stopped);
  check('back on the new-receipt page with the saved receipt listed',
        !e.$('sessionWrap').classList.contains('d-none') && e.$('sessionList').children.length === 1);
  check('the card says it is reading', e.$('sessionList').textContent.includes('Reading total and date'));
  check('the card notes it has 2 photos', e.$('sessionList').textContent.includes('2 photos'));
  e.w.close();

  // ---- the live verdict ---------------------------------------------------------------------------------------------------------
  console.log('\n== verdicts appear on the saved card');
  const quickNew = { success: true, status: 'processing', quick_status: 'done', dup_status: 'new', matches: [], merchant: 'Metro Pawn', amount: 682.07, date: '2026-10-01' };
  e = await boot({ statuses: [quickNew, Object.assign({}, quickNew, { status: 'ready' })] });
  await e.open(); await e.shoot(); e.$('camDone').click(); await sleep(300);
  const card = () => e.$('sessionList').firstChild;
  check('shows merchant, total and date', card().textContent.includes('Metro Pawn') && card().textContent.includes('$682.07') && card().textContent.includes('2026-10-01'), card().textContent);
  check('green "new receipt" verdict', card().classList.contains('new') && card().textContent.includes('New receipt'));
  await sleep(2100);
  check('then says it is fully read', card().textContent.includes('ready to approve'), card().textContent);
  e.w.close();

  const dup = Object.assign({}, quickNew, { dup_status: 'duplicate', matches: [{ kind: 'expense', reason: 'same_amount_date', id: 7, merchant: 'Metro Pawn', amount: 682.07, date: '2026-10-01' }] });
  e = await boot({ statuses: [dup] });
  await e.open(); await e.shoot(); e.$('camDone').click(); await sleep(300);
  check('duplicate of a saved receipt is flagged in red and names the match',
        card().classList.contains('duplicate') && card().textContent.includes('Possible duplicate') && card().textContent.includes('(saved)'), card().textContent);
  e.w.close();

  const unreadable = { success: true, status: 'processing', quick_status: 'failed', dup_status: 'unknown', matches: [], merchant: null, amount: null, date: null };
  e = await boot({ statuses: [unreadable] });
  await e.open(); await e.shoot(); e.$('camDone').click(); await sleep(300);
  check('unreadable total/date is explained', card().textContent.includes("Couldn't read the total or date"), card().textContent);
  e.w.close();

  // ---- guard rails ---------------------------------------------------------------------------------------------------------------------
  console.log('\n== guard rails');
  e = await boot();
  await e.open(); await e.shoot();
  e.$('camAdd').click(); await sleep(50);
  e.nextShotSame = e.shotBytes;                                      // the same picture again
  await e.shoot();
  check('an identical shot is rejected with a hint, not added', !e.$('camToast').hidden && e.$('camToast').textContent.includes('Same as part 1') && !e.visible('camReview'), e.$('camToast').textContent);
  e.nextShotSame = null;
  e.w.close();

  e = await boot();
  e.submitFail = 1;
  await e.open(); await e.shoot(); e.$('camAdd').click(); await sleep(50); await e.shoot();
  e.$('camDone').click(); await sleep(250);
  check('a failed upload keeps the camera open with the message', !e.$('camOverlay').hidden && !e.$('camError').hidden && e.$('camError').textContent.includes('Upload failed'));
  check('the Done button is restored so you can retry', e.$('camDone').textContent.includes('Done') && !e.$('camDone').disabled);
  e.$('camDone').click(); await sleep(250);
  check('retrying sends both parts (nothing was lost)', e.submissions.length === 1 && e.submissions[0].getAll('photos').length === 2);
  e.w.close();

  e = await boot();
  await e.open(); await e.shoot(); e.$('camAdd').click(); await sleep(50);
  e.confirmAnswer = false; e.$('camClose').click(); await sleep(50);
  check('cancel with photos taken asks first, and "no" keeps everything', !e.$('camOverlay').hidden && e.confirms.length === 1);
  e.confirmAnswer = true; e.$('camClose').click(); await sleep(50);
  check('confirming discards, closes and releases the camera', e.$('camOverlay').hidden && e.tracks[0].stopped && e.submissions.length === 0);
  e.w.close();

  e = await boot();
  await e.open(); e.$('camClose').click(); await sleep(50);
  check('cancel with nothing taken closes without asking', e.$('camOverlay').hidden && e.confirms.length === 0);
  e.w.close();

  e = await boot();
  await e.open();
  for (let i = 0; i < 8; i++) { await e.shoot(); if (i < 7) { e.$('camAdd').click(); await sleep(30); } }
  check('the 8th photo can be Done but not extended', e.visible('camReview') && e.$('camAdd').disabled && !e.$('camDone').disabled);
  e.$('camDone').click(); await sleep(250);
  check('all 8 photos are sent', e.submissions[0].getAll('photos').length === 8);
  e.w.close();

  e = await boot({ denied: true });
  await e.open();
  check('a blocked camera permission is explained and the fallback opens', e.$('camOverlay').hidden && e.$('errorBox').textContent.includes('permission') && e.$('otherWays').open);
  e.w.close();

  // ---- app in the background / Back button ------------------------------------------------------------------------------------------------
  console.log('\n== switching apps and the Back button');
  e = await boot();
  await e.open(); await e.shoot(); e.$('camAdd').click(); await sleep(50);
  Object.defineProperty(e.d, 'hidden', { value: true, configurable: true });
  e.d.dispatchEvent(new e.w.Event('visibilitychange')); await sleep(50);
  check('the camera is released while the app is in the background', e.tracks[0].stopped);
  Object.defineProperty(e.d, 'hidden', { value: false, configurable: true });
  e.d.dispatchEvent(new e.w.Event('visibilitychange')); await sleep(150);
  check('it comes back when you return, and your photos are kept', e.getUserMediaCalls === 2 && !e.tracks[1].stopped && e.$('camPart').textContent.startsWith('Part 2'));
  e.confirmAnswer = false;
  e.w.dispatchEvent(new e.w.PopStateEvent('popstate')); await sleep(50);
  check('Back with photos taken asks before throwing them away', !e.$('camOverlay').hidden && e.confirms.length >= 1);
  e.confirmAnswer = true;
  e.w.dispatchEvent(new e.w.PopStateEvent('popstate')); await sleep(50);
  check('confirming Back closes the camera', e.$('camOverlay').hidden);
  e.w.close();

  // ---- one receipt after another --------------------------------------------------------------------------------------------------------------
  console.log('\n== receipt after receipt');
  e = await boot();
  await e.open(); await e.shoot(); e.$('camDone').click(); await sleep(250);
  await e.open();
  check('reopening starts a fresh receipt at Part 1', e.$('camPart').textContent === 'Part 1');
  await e.shoot(); e.$('camAdd').click(); await sleep(50); await e.shoot(); e.$('camAdd').click(); await sleep(50); await e.shoot();
  e.$('camDone').click(); await sleep(250);
  check('the second receipt has only its own 3 photos', e.submissions.length === 2 && e.submissions[0].getAll('photos').length === 1 && e.submissions[1].getAll('photos').length === 3);
  check('both are listed, newest first', e.$('sessionList').children.length === 2 && e.$('sessionList').firstChild.textContent.includes('3 photos'));
  check('camera asked for twice, released twice', e.getUserMediaCalls === 2 && e.tracks.every(t => t.stopped));
  e.w.close();

  // ---- the older ways still work ------------------------------------------------------------------------------------------------------------------
  console.log('\n== gallery / phone camera app (unchanged)');
  e = await boot();
  const input = e.$('galleryInput');
  Object.defineProperty(input, 'files', { configurable: true, value: [new e.w.File([new Uint8Array(3000).fill(9)], 'a.jpg', { type: 'image/jpeg' }), new e.w.File([new Uint8Array(3000).fill(10)], 'b.jpg', { type: 'image/jpeg' })] });
  input.dispatchEvent(new e.w.Event('change')); await sleep(500);
  check('gallery photos are listed and the save bar appears', e.$('photoList').children.length === 2 && !e.$('captureBar').classList.contains('d-none') && e.$('saveLabel').textContent.includes('2 photos'));
  e.$('saveBtn').click(); await sleep(300);
  check('saving sends them as one receipt and lists it', e.submissions.length === 1 && e.submissions[0].getAll('photos').length === 2 && e.$('sessionList').children.length === 1);
  check('the gallery list and save bar are cleared for the next one', e.$('photoList').children.length === 0 && e.$('captureBar').classList.contains('d-none'));
  e.w.close();

  console.log(failures ? `\n${failures} FAILED` : '\nALL PASSED');
  process.exit(failures ? 1 : 0);
})();
