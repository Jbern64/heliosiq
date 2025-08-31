// HeliosIQ Cloudflare Worker — full, optimized
// API: /api/geocode, /api/autocomplete, /api/reverse, /api/reverse_batch (POST),
//      /api/overpass, /api/yearbuilt (POST), /api/owner (POST), /api/njgin/parcel
// Env: USER_AGENT, REGRID_TOKEN, ESTATED_API_KEY, NJGIN_FEATURE_URL

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const cors = corsHeaders(request);
    if (request.method === 'OPTIONS') return new Response(null, { headers: cors });

    try {
      // --- GEOCODE (Nominatim search) ---
      if (url.pathname === '/api/geocode') {
        const q = url.searchParams.get('q') || '';
        const up = new URL('https://nominatim.openstreetmap.org/search');
        up.searchParams.set('q', q);
        up.searchParams.set('format', 'jsonv2');
        up.searchParams.set('limit', '1');
        return await cacheGET(up, env, cors, 60 * 60 * 24 * 7);
      }

      // --- AUTOCOMPLETE (Nominatim search, multi) ---
      if (url.pathname === '/api/autocomplete') {
        const q = url.searchParams.get('q') || '';
        const limit = url.searchParams.get('limit') || '8';
        const up = new URL('https://nominatim.openstreetmap.org/search');
        up.searchParams.set('q', q);
        up.searchParams.set('format', 'jsonv2');
        up.searchParams.set('addressdetails', '1');
        up.searchParams.set('limit', limit);
        return await cacheGET(up, env, cors, 60 * 60 * 24 * 3);
      }

      // --- REVERSE (single) ---
      if (url.pathname === '/api/reverse') {
        const lat = url.searchParams.get('lat') || '';
        const lon = url.searchParams.get('lon') || '';
        const up = new URL('https://nominatim.openstreetmap.org/reverse');
        up.searchParams.set('lat', lat);
        up.searchParams.set('lon', lon);
        up.searchParams.set('format', 'jsonv2');
        up.searchParams.set('zoom', url.searchParams.get('zoom') || '18');
        up.searchParams.set('addressdetails', url.searchParams.get('addressdetails') || '1');
        return await cacheGET(up, env, cors, 60 * 60 * 24 * 30);
      }

      // --- REVERSE (batch) ---
      if (url.pathname === '/api/reverse_batch' && request.method === 'POST') {
        const body = await readJSON(request).catch(() => ({}));
        const points = Array.isArray(body.points) ? body.points.slice(0, 200) : [];
        const zoom = String(body.zoom || '18');
        const addr = String(body.addressdetails || '1');
        const results = await pool(points, 3, async (pt) => {
          const up = new URL('https://nominatim.openstreetmap.org/reverse');
          up.searchParams.set('lat', String(pt.lat || ''));
          up.searchParams.set('lon', String(pt.lon || ''));
          up.searchParams.set('format', 'jsonv2');
          up.searchParams.set('zoom', zoom);
          up.searchParams.set('addressdetails', addr);
          const r = await fetch(up.toString(), { headers: { 'User-Agent': userAgent(env) } });
          if (!r.ok) return null; return r.json();
        });
        return json(results, 200, cors);
      }

      // --- OVERPASS (buildings within radius) ---
      if (url.pathname === '/api/overpass') {
        const lat = parseFloat(url.searchParams.get('lat') || '0');
        const lon = parseFloat(url.searchParams.get('lon') || '0');
        const radius_m = parseInt(url.searchParams.get('radius_m') || '40234', 10); // ~25 mi
        const useRegex = 'industrial|commercial|school|education|apartment|residential';
        const ql = `
[out:json][timeout:180];
(
  way["building"~"^(industrial|commercial|school|apartments)$"](around:${radius_m},${lat},${lon});
  relation["building"~"^(industrial|commercial|school|apartments)$"](around:${radius_m},${lat},${lon});
  way["amenity"="school"](around:${radius_m},${lat},${lon});
  relation["amenity"="school"](around:${radius_m},${lat},${lon});
  way["building:use"~"${useRegex}"](around:${radius_m},${lat},${lon});
  relation["building:use"~"${useRegex}"](around:${radius_m},${lat},${lon});
);
out tags center geom;`.trim();
        const form = new URLSearchParams(); form.set('data', ql);
        const resp = await fetch('https://overpass-api.de/api/interpreter', {
          method: 'POST', headers: { 'User-Agent': userAgent(env), 'Content-Type': 'application/x-www-form-urlencoded' }, body: form
        });
        return wrap(resp, cors, 60 * 60 * 6); // 6h cache hint
      }

      // --- YEAR BUILT (merge sources) ---
      if (url.pathname === '/api/yearbuilt' && request.method === 'POST') {
        const body = await readJSON(request).catch(() => ({}));
        const y1 = pickYear(body.osm_year_candidates || []);
        if (y1) return json({ year_built: y1, source: 'OSM' }, 200, cors);
        if (body.wikidata) {
          const y2 = await fromWikidata(body.wikidata, env);
          if (y2) return json({ year_built: y2, source: 'Wikidata' }, 200, cors);
        }
        if (env.REGRID_TOKEN && body.address) {
          const y3 = await fromRegrid(body.address, env);
          if (y3) return json({ year_built: y3, source: 'Regrid' }, 200, cors);
        }
        if (env.ESTATED_API_KEY && body.address) {
          const y4 = await fromEstated(body.address, env);
          if (y4) return json({ year_built: y4, source: 'Estated' }, 200, cors);
        }
        return json({ year_built: null, source: null }, 200, cors);
      }

      // --- OWNER (Regrid first, Estated fallback) ---
      if (url.pathname === '/api/owner' && request.method === 'POST') {
        const body = await readJSON(request).catch(() => ({}));
        const addr = String(body.combined_address || '');
        if (!addr) return json({}, 200, cors);
        // Regrid
        if (env.REGRID_TOKEN) {
          const up = new URL('https://api.regrid.com/api/v1/parcels/combined_address');
          up.searchParams.set('combined_address', addr);
          up.searchParams.set('token', env.REGRID_TOKEN);
          const r = await fetch(up.toString(), { headers: { 'User-Agent': userAgent(env) } });
          if (r.ok) {
            const j = await r.json();
            const rec = j?.parcel || (Array.isArray(j?.results) && j.results[0]) || (Array.isArray(j?.parcels) && j.parcels[0]) || null;
            if (rec) {
              const owner_name = rec.owner || rec.owner_name || rec.owner1 || null;
              const mailing = rec.mailing_addr || rec.mail_address || rec.mailing_address_line1 || null;
              return json({ owner_name, owner_mailing_address: mailing }, 200, cors);
            }
          }
        }
        // Estated
        if (env.ESTATED_API_KEY) {
          const up = new URL('https://api.estated.com/property/v3');
          up.searchParams.set('token', env.ESTATED_API_KEY);
          up.searchParams.set('combined_address', addr);
          const r = await fetch(up.toString(), { headers: { 'User-Agent': userAgent(env) } });
          if (r.ok) {
            const j = await r.json();
            const prop = Array.isArray(j?.properties) && j.properties[0];
            if (prop) {
              const owners = prop.owner || prop.owners || [];
              const one = Array.isArray(owners) ? owners[0] : owners;
              const name = one?.name || [one?.first_name, one?.last_name].filter(Boolean).join(' ') || one?.mailing_name || null;
              const contact = one?.contact || {};
              const email = contact?.email || null;
              const phone = contact?.phone || null;
              const mail = one?.mailing_address || one?.mail_address || {};
              const mailing = [mail.line1 || mail.street, mail.city, mail.state, mail.zip].filter(Boolean).join(', ');
              return json({ owner_name: name, owner_email: email, owner_phone: phone, owner_mailing_address: mailing }, 200, cors);
            }
          }
        }
        return json({}, 200, cors);
      }

      // --- NJGIN PARCEL (ArcGIS) ---
      if (url.pathname === '/api/njgin/parcel') {
        const lat = parseFloat(url.searchParams.get('lat') || '');
        const lon = parseFloat(url.searchParams.get('lon') || '');
        if (!lat || !lon) return json({ error: 'lat/lon required' }, 400, cors);
        if (!env.NJGIN_FEATURE_URL) return json({ error: 'NJGIN_FEATURE_URL not set' }, 500, cors);
        const arc = new URL(env.NJGIN_FEATURE_URL.replace(/\/query$/, '') + '/query');
        const geom = JSON.stringify({ x: lon, y: lat, spatialReference: { wkid: 4326 } });
        arc.searchParams.set('f', 'json');
        arc.searchParams.set('geometry', geom);
        arc.searchParams.set('geometryType', 'esriGeometryPoint');
        arc.searchParams.set('inSR', '4326');
        arc.searchParams.set('spatialRel', 'esriSpatialRelIntersects');
        arc.searchParams.set('outFields', '*');
        arc.searchParams.set('returnGeometry', 'true');

        const key = new Request(arc.toString(), { method: 'GET' });
        const cache = caches.default;
        let resp = await cache.match(key);
        if (!resp) {
          const r = await fetch(arc.toString(), { headers: { 'User-Agent': userAgent(env) } });
          if (!r.ok) return json({ error: 'NJGIN query failed', status: r.status }, r.status, cors);
          const j = await r.json();
          const feature = Array.isArray(j.features) && j.features[0];
          let out = {};
          if (feature && feature.attributes) {
            const a = feature.attributes;
            const pick = (...cands) => { const k = cands.find((k) => k in a && a[k] != null && a[k] !== ''); return k ? a[k] : null; };
            const owner = pick('OWNER', 'OWNERNAME', 'OWNERNME1', 'OWN_NAME', 'PROP_OWNER', 'MAILNAME');
            const mail1 = pick('MAILADDR1', 'MAILADD1', 'MAIL_ADD1', 'MAILADDRESS', 'MADDR1');
            const mail2 = pick('MAILADDR2', 'MAILADD2', 'MAIL_ADD2', 'MADDR2');
            const mailCity = pick('MAILCITY', 'MCITY', 'MAIL_CITY');
            const mailState = pick('MAILSTATE', 'MSTATE', 'MAIL_STATE');
            const mailZip = pick('MAILZIP', 'MZIP', 'MAIL_ZIP');
            const addr = [mail1, mail2].filter(Boolean).join(', ');
            const mailing = [addr, mailCity, mailState, mailZip].filter(Boolean).join(', ');
            const landUse = pick('LU', 'LANDUSE', 'LUC', 'CLASS');
            const yearBuilt = pick('YEAR_BUILT', 'YRBUILT', 'YR_BLT', 'YRBLT', 'YEARBLT');
            const sqft = pick('BLDG_SQFT', 'BLDGSQFT', 'SQFT', 'GROSS_AREA');
            const apn = pick('PAMS_PIN', 'PARCEL_ID', 'PIN', 'BLK_LOT', 'LOT');
            const situs = pick('SITUS', 'LOCATION', 'PROPLOC', 'SITE_ADDR', 'ADDRESS');
            out = { owner_name: owner, owner_mailing_address: mailing, land_use: landUse, year_built: yearBuilt, building_sqft: sqft, apn, situs_address: situs, raw: a };
          }
          resp = json(out, 200, cors);
          const clone = new Response(resp.body, resp);
          clone.headers.set('Cache-Control', 'public, max-age=1209600');
          await cache.put(key, clone.clone());
          return clone;
        }
        return wrap(resp, cors);
      }

      // --- HEALTH ---
      if (url.pathname === '/api/health') {
        return json({ ok: true, now: Date.now() }, 200, cors);
      }

      return json({ error: 'Not found' }, 404, cors);
    } catch (e) {
      return json({ error: e?.message || String(e) }, 500, cors);
    }
  }
}

// ===== Helpers =====
function corsHeaders(req) {
  const origin = req.headers.get('Origin') || '*';
  return {
    'Access-Control-Allow-Origin': origin,
    'Access-Control-Allow-Methods': 'GET,POST,OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Vary': 'Origin'
  };
}
function userAgent(env) { return env.USER_AGENT || 'heliosiq/1.0 (contact: you@example.com)'; }
function json(obj, status, cors) { return new Response(JSON.stringify(obj), { status, headers: { ...cors, 'Content-Type': 'application/json' } }); }
function wrap(resp, cors, maxAge) { const r = new Response(resp.body, resp); if (maxAge) r.headers.set('Cache-Control', `public, max-age=${maxAge}`); Object.entries(cors).forEach(([k,v])=>r.headers.set(k,v)); return r; }
async function readJSON(req){ return req.json(); }
async function cacheGET(up, env, cors, ttlSeconds = 3600){ const cache = caches.default; const key = new Request(up.toString(), { method: 'GET' }); let resp = await cache.match(key); if (!resp) { resp = await fetch(up.toString(), { headers: { 'User-Agent': userAgent(env) } }); if (resp.ok) { const clone = new Response(resp.body, resp); clone.headers.set('Cache-Control', `public, max-age=${ttlSeconds}`); await cache.put(key, clone.clone()); return wrap(clone, cors); } } return wrap(resp, cors); }
async function pool(items, concurrency, worker){ const res = new Array(items.length); let i=0; const runners = new Array(concurrency).fill(0).map(async ()=>{ while(i<items.length){ const idx=i++; try{ res[idx]=await worker(items[idx]); } catch{ res[idx]=null; } } }); await Promise.all(runners); return res; }
function pickYear(arr){ for(const v of arr||[]){ const m = String(v).match(/(18|19|20)\d{2}/); if(m){ const y=parseInt(m[0],10); if(y>=1800 && y<=2035) return y; } } return null; }
async function fromWikidata(qid, env){ try{ const u = `https://www.wikidata.org/wiki/Special:EntityData/${encodeURIComponent(qid)}.json`; const r = await fetch(u, { headers: { 'User-Agent': userAgent(env) } }); if(!r.ok) return null; const j = await r.json(); const entity = j?.entities?.[qid]; if(!entity) return null; const claims = entity.claims || {}; const cand = [...getYearFromClaims(claims.P571), ...getYearFromClaims(claims.P1619)]; return pickYear(cand); } catch { return null; } }
function getYearFromClaims(claim){ if(!Array.isArray(claim)) return []; const out=[]; for(const c of claim){ const t=c?.mainsnak?.datavalue?.value?.time; if(t){ const m=String(t).match(/(18|19|20)\d{2}/); if(m) out.push(m[0]); } } return out; }
async function fromRegrid(address, env){ try{ const u=new URL('https://api.regrid.com/api/v1/parcels/combined_address'); u.searchParams.set('combined_address', address); u.searchParams.set('token', env.REGRID_TOKEN); const r=await fetch(u.toString(), { headers: { 'User-Agent': userAgent(env) } }); if(!r.ok) return null; const j=await r.json(); const rec = j?.parcel || (Array.isArray(j?.results) && j.results[0]) || (Array.isArray(j?.parcels) && j.parcels[0]) || null; if(!rec) return null; const y = rec.year_built || rec.yr_blt || rec.yrbuilt || rec.yr_built; return pickYear([y]); } catch { return null; } }
async function fromEstated(address, env){ try{ const u=new URL('https://api.estated.com/property/v3'); u.searchParams.set('token', env.ESTATED_API_KEY); u.searchParams.set('combined_address', address); const r=await fetch(u.toString(), { headers: { 'User-Agent': userAgent(env) } }); if(!r.ok) return null; const j=await r.json(); const prop = Array.isArray(j?.properties) && j.properties[0]; if(!prop) return null; const y = prop?.structure?.year_built || prop?.building?.year_built || prop?.summary?.year_built; return pickYear([y]); } catch { return null; } }
