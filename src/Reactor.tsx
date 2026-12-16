import { memo, useEffect, useRef } from "react";
import type { Activity } from "./fx/activity";
import { ACTIVE_FRAME_MS, QUIET_FRAME_MS, frameDue } from "./fx/pacer";
import { useTheme } from "./theme";

const COILS = 10;
const TICKS = 60;

// How lit the coils are, and how fast the chase light runs around them (deg/s), per activity.
const LIGHT: Record<Activity, number> = { idle: 0.28, typing: 0.4, listening: 0.95, thinking: 0.75, speaking: 0.6, error: 0.12, offline: 0.05 };
const CHASE: Record<Activity, number> = { idle: 18, typing: 30, listening: 60, thinking: 220, speaking: 90, error: 6, offline: 0 };
// How hard the instrument rings spin up, relative to idle.
const DRIVE: Record<Activity, number> = { idle: 1, typing: 1.4, listening: 2.2, thinking: 4.5, speaking: 2.8, error: 0.4, offline: 0 };

const rad = (deg: number) => ((deg - 90) * Math.PI) / 180;
const pt = (r: number, deg: number) => `${(200 + r * Math.cos(rad(deg))).toFixed(2)} ${(200 + r * Math.sin(rad(deg))).toFixed(2)}`;

/** Equilateral triangle centred on the reactor, pointing down like the Mark VI chest piece. */
function triangle(r: number): string {
  return [180, 300, 60].map((deg) => pt(r, deg).replace(" ", ",")).join(" ");
}

/** A ring sector from r0 to r1 spanning `span` degrees, starting at `from` (0 = 12 o'clock). */
function sector(r0: number, r1: number, span: number, from = 0): string {
  const large = span > 180 ? 1 : 0;
  return `M ${pt(r1, from)} A ${r1} ${r1} 0 ${large} 1 ${pt(r1, from + span)} L ${pt(r0, from + span)} A ${r0} ${r0} 0 ${large} 0 ${pt(r0, from)} Z`;
}

/** An open arc of radius r from `from` spanning `span` degrees. */
function arc(r: number, from: number, span: number): string {
  return `M ${pt(r, from)} A ${r} ${r} 0 ${span > 180 ? 1 : 0} 1 ${pt(r, from + span)}`;
}

const range = (n: number) => Array.from({ length: n }, (_, i) => i);
const BARS = 64;

/**
 * The arc reactor: 1 static mechanical/glass base SVG + 4 lightweight animated SVG layers
 * inside a self-contained `-50 -50 500 500` viewBox with zero live SVG Gaussian blur filters.
 */
const Reactor = memo(function Reactor({
  activity,
  label,
  reducedEffects = false,
}: {
  activity: Activity;
  label: string;
  reducedEffects?: boolean;
}) {
  const ringA = useRef<SVGSVGElement>(null);
  const ringB = useRef<SVGSVGElement>(null);
  const ringC = useRef<SVGSVGElement>(null);
  const coilsLit = useRef<SVGGElement>(null);
  const chase = useRef<SVGGElement>(null);
  const inner = useRef<SVGGElement>(null);
  const waves = useRef<SVGGElement>(null);
  const bars = useRef<SVGGElement>(null);
  const ripple = useRef<SVGGElement>(null);
  const think = useRef<SVGGElement>(null);
  const scan = useRef<SVGGElement>(null);
  const core = useRef<SVGGElement>(null);
  const activityRef = useRef(activity);
  activityRef.current = activity;
  const lightTheme = useTheme() === "light";
  const pal = lightTheme
    ? {
        hotCenter: "#eef4ff",
        hotMid: "#b8d0ff",
        metal: ["#b6c5d6", "#dee7f0", "#c9d5e3", "#d4dfeb"],
        metal2: ["#ccd8e6", "#eef3f8", "#bfcdda"],
        copper: ["#7c5d43", "#a57b56", "#be9168", "#7c5d43"],
        outerRim: "#7d92a8",
        innerRim: "#8da1b5",
        tick: "#5a728a",
        notchFill: "#dce5ef",
        notchStroke: "#97abc0",
        screwStroke: "#5e748b",
        screwCross: "#43566b",
        bedOuter: "#a6b8ca",
        bedFill: "#dce5ef",
        bedInner: "#899db2",
        strutStroke: "#90a4b8",
        strutCenter: "#e4ecf4",
        hubFill: "#edf2f8",
        hubStroke: "#98acc0",
        ringLight: "#1d5bf0",
        nodeFill: "#eef3f8",
        nodeCore: "#1d5bf0",
        glassHighlight: "#1d5bf0",
        glassStop: "#b8d0ff",
        glassOpacity: 0.28,
        sparkWhite: "#1d5bf0",
        coreDot: "#dce8ff",
      }
    : {
        hotCenter: "#ffffff",
        hotMid: "#e6fbff",
        metal: ["#4a5d69", "#1a2731", "#33444f", "#141f27"],
        metal2: ["#2c3b45", "#0d161c", "#26343e"],
        copper: ["#3d2a1c", "#8a5d3a", "#b07a4d", "#3d2a1c"],
        outerRim: "#6d8592",
        innerRim: "#000",
        tick: "#93abb8",
        notchFill: "#05090c",
        notchStroke: "#3a4b56",
        screwStroke: "#8aa3b0",
        screwCross: "#0b1217",
        bedOuter: "#2a3944",
        bedFill: "#0a141a",
        bedInner: "#1e2c35",
        strutStroke: "#3c4e59",
        strutCenter: "#0c151b",
        hubFill: "#071118",
        hubStroke: "#24333d",
        ringLight: "#dff8ff",
        nodeFill: "#06121a",
        nodeCore: "#e8fbff",
        glassHighlight: "#ffffff",
        glassStop: "#ffffff",
        glassOpacity: 0.55,
        sparkWhite: "#ffffff",
        coreDot: "#ffffff",
      };

  useEffect(() => {
    const reduced = reducedEffects || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced) {
      if (ringA.current) ringA.current.style.transform = "";
      if (ringB.current) ringB.current.style.transform = "";
      if (ringC.current) ringC.current.style.transform = "";
      if (coilsLit.current) coilsLit.current.style.opacity = "0.28";
      if (chase.current) chase.current.style.opacity = "0";
      if (bars.current) bars.current.style.opacity = "0";
      if (ripple.current) ripple.current.style.opacity = "0";
      if (think.current) think.current.style.opacity = "0";
      if (scan.current) scan.current.style.opacity = "0";
      if (core.current) {
        core.current.removeAttribute("transform");
        core.current.style.opacity = activityRef.current === "offline" ? "0.35" : "0.92";
      }
      return;
    }

    const angle = { chase: 0, a: 0, b: 0, c: 0, inner: 0, think: 0, scan: 0 };
    const levelQueue: { at: number; v: number; who: string }[] = [];
    let voice = 0;
    let voiceTarget = 0;
    let voiceWho = "jarvis";
    let lastLevelAt = 0;
    let thinking = 0;
    const barEls = () => (bars.current ? Array.from(bars.current.querySelectorAll<SVGRectElement>("rect")) : []);
    let barCache: SVGRectElement[] = [];
    let chaseSpeed = CHASE.idle;
    let light = LIGHT.idle;
    let drive = DRIVE.idle;
    let energy = 0;
    let last = performance.now();
    let raf = 0;
    let rippleZeroed = false;
    let barsZeroed = false;
    let thinkZeroed = false;
    let scanZeroed = false;
    const slot = { v: -1 };
    const spinSvg = (el: SVGSVGElement | null, deg: number) => {
      if (el) el.style.transform = `rotate(${deg.toFixed(2)}deg)`;
    };
    const spinGroup = (el: SVGGElement | null, deg: number) => {
      if (el) el.setAttribute("transform", `rotate(${deg.toFixed(2)} 200 200)`);
    };
    const scaleGroup = (el: SVGGElement | null, s: number) => {
      if (el) el.setAttribute("transform", `translate(200 200) scale(${s.toFixed(3)}) translate(-200 -200)`);
    };

    const frame = (now: number) => {
      if (document.hidden) return;
      const act = activityRef.current;
      const isQuiet =
        (act === "idle" || act === "offline") &&
        energy <= 0.001 &&
        voice <= 0.005 &&
        thinking <= 0.01 &&
        levelQueue.length === 0;
      if (!frameDue(now, slot, isQuiet ? QUIET_FRAME_MS : ACTIVE_FRAME_MS)) {
        raf = requestAnimationFrame(frame);
        return;
      }
      const dt = Math.min((now - last) / 1000, 0.2);
      last = now;
      const k = Math.min(dt * 2.5, 1);
      chaseSpeed += (CHASE[act] - chaseSpeed) * k;
      light += (LIGHT[act] - light) * k;
      drive += (DRIVE[act] - drive) * k;
      energy = Math.max(0, energy - dt * 1.4);
      const d = drive + energy * 3;
      angle.chase = (angle.chase + chaseSpeed * dt) % 360;
      angle.a = (angle.a + 4 * d * dt) % 360;
      angle.b = (angle.b - 7 * d * dt) % 360;
      angle.c = (angle.c + 11 * d * dt) % 360;
      angle.inner = (angle.inner - 9 * d * dt) % 360;

      while (levelQueue.length && levelQueue[0].at <= now) {
        const l = levelQueue.shift()!;
        voiceTarget = l.v;
        voiceWho = l.who;
        lastLevelAt = now;
      }
      if (now - lastLevelAt > 160) voiceTarget = 0;
      voice += (voiceTarget - voice) * Math.min(dt * (voiceTarget > voice ? 22 : 9), 1);
      thinking += ((act === "thinking" ? 1 : 0) - thinking) * Math.min(dt * 3, 1);
      angle.think = (angle.think + 150 * dt) % 360;
      angle.scan = (angle.scan - 70 * dt) % 360;

      const pulse = act === "thinking" ? Math.sin(now / 160) * 0.5 + 0.5 : Math.sin(now / 1100) * 0.5 + 0.5;
      const flicker = 0.94 + Math.sin(now / 47) * 0.03 + Math.sin(now / 131) * 0.03;

      spinSvg(ringA.current, angle.a);
      spinSvg(ringB.current, angle.b);
      spinSvg(ringC.current, angle.c);
      spinGroup(inner.current, angle.inner);

      if (chase.current) {
        spinGroup(chase.current, angle.chase);
        chase.current.style.opacity = Math.min(1, light * 1.25 + energy * 0.4).toFixed(2);
      }
      if (coilsLit.current) {
        coilsLit.current.style.opacity = Math.min(1, light * (0.75 + pulse * 0.35) + energy * 0.5).toFixed(2);
      }
      if (core.current) {
        scaleGroup(core.current, 1 + pulse * (act === "thinking" ? 0.12 : 0.05) + energy * 0.35 + voice * 0.32);
        core.current.style.opacity = (act === "offline" ? 0.35 : flicker).toFixed(3);
      }
      if (ripple.current) {
        if (voice > 0.005 || !rippleZeroed) {
          rippleZeroed = voice <= 0.005;
          ripple.current.style.opacity = rippleZeroed ? "0" : Math.min(1, voice * 1.6).toFixed(2);
          scaleGroup(ripple.current, 1 + voice * 0.14);
          ripple.current.classList.toggle("user", voiceWho === "user");
        }
      }
      if (bars.current) {
        if (voice > 0.01) {
          barsZeroed = false;
          bars.current.style.opacity = Math.min(1, voice * 2.2).toFixed(2);
          bars.current.classList.toggle("user", voiceWho === "user");
          if (barCache.length !== BARS) barCache = barEls();
          const t = now / 1000;
          for (let i = 0; i < barCache.length; i++) {
            const shape = 0.3 + 0.7 * Math.abs(Math.sin(i * 0.83 + t * (5 + (i % 7))) * Math.cos(i * 0.31 - t * 3.1));
            barCache[i].style.transform = `scaleY(${(0.08 + voice * shape * 1.1).toFixed(3)})`;
          }
        } else if (!barsZeroed) {
          barsZeroed = true;
          bars.current.style.opacity = "0";
        }
      }
      if (think.current) {
        if (thinking > 0.01 || !thinkZeroed) {
          thinkZeroed = thinking <= 0.01;
          think.current.style.opacity = thinkZeroed ? "0" : thinking.toFixed(2);
          spinGroup(think.current, angle.think);
        }
      }
      if (scan.current) {
        if (thinking > 0.01 || !scanZeroed) {
          scanZeroed = thinking <= 0.01;
          scan.current.style.opacity = scanZeroed ? "0" : (thinking * 0.9).toFixed(2);
          spinGroup(scan.current, angle.scan);
        }
      }
      if (!document.hidden) raf = requestAnimationFrame(frame);
    };

    const onPulse = () => {
      energy = Math.min(1, energy + 0.3);
    };
    const onLevels = (e: Event) => {
      if (document.hidden) return;
      const { who, v } = (e as CustomEvent<{ who: string; v: number[] }>).detail;
      const start = Math.max(performance.now(), levelQueue.length ? levelQueue[levelQueue.length - 1].at + 50 : 0);
      v.forEach((x, i) => levelQueue.push({ at: start + i * 50, v: x, who }));
      if (levelQueue.length > 40) levelQueue.splice(0, levelQueue.length - 40);
    };
    const onSend = () => {
      energy = 1;
      const g = waves.current;
      if (!g || document.hidden) return;
      const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      c.setAttribute("cx", "200");
      c.setAttribute("cy", "200");
      c.setAttribute("r", "30");
      c.setAttribute("class", "shockwave");
      g.appendChild(c);
      window.setTimeout(() => c.remove(), 1300);
    };
    const onVis = () => {
      cancelAnimationFrame(raf);
      if (!document.hidden) {
        last = performance.now();
        raf = requestAnimationFrame(frame);
      }
    };

    raf = requestAnimationFrame(frame);
    window.addEventListener("jarvis:pulse", onPulse);
    window.addEventListener("jarvis:levels", onLevels);
    window.addEventListener("jarvis:send", onSend);
    document.addEventListener("visibilitychange", onVis);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("jarvis:pulse", onPulse);
      window.removeEventListener("jarvis:levels", onLevels);
      window.removeEventListener("jarvis:send", onSend);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [reducedEffects]);

  useEffect(() => {
    const reduced = reducedEffects || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced && core.current) {
      core.current.style.opacity = activity === "offline" ? "0.35" : "0.92";
    }
  }, [activity, reducedEffects]);

  const coil = (i: number, lit: boolean) => (
    <g key={i} transform={`rotate(${(i * 360) / COILS} 200 200)`}>
      <rect x="183" y="42" width="34" height="56" rx="5" className={lit ? "coil-lit" : "coil"} />
      {!lit && (
        <>
          {range(13).map((w) => <line key={w} x1="185.5" x2="214.5" y1={46 + w * 4} y2={46 + w * 4} className="winding" />)}
          <rect x="180" y="38" width="40" height="7" rx="2" className="coil-cap" />
          <rect x="180" y="95" width="40" height="7" rx="2" className="coil-cap" />
          <circle cx="185" cy="41.5" r="1.4" className="rivet" />
          <circle cx="215" cy="41.5" r="1.4" className="rivet" />
          <circle cx="185" cy="98.5" r="1.4" className="rivet" />
          <circle cx="215" cy="98.5" r="1.4" className="rivet" />
          <line x1="200" x2="200" y1="102" y2="110" className="lead" />
        </>
      )}
    </g>
  );

  return (
    <div className={`reactor ${activity}`} role="img" aria-label={`JARVIS arc reactor: ${label}`}>
      {/* Layer 1 (static): shared gradients/patterns, ambient halo, housing, ticks, unlit coils, hub, lens, glass, waves */}
      <svg className="layer" viewBox="-50 -50 500 500">
        <defs>
          <radialGradient id="halo" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="var(--core)" stopOpacity="0.34" />
            <stop offset="52%" stopColor="var(--core)" stopOpacity="0.10" />
            <stop offset="100%" stopColor="var(--core)" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="hot" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor={pal.hotCenter} />
            <stop offset="35%" stopColor={pal.hotMid} />
            <stop offset="68%" stopColor="var(--core)" stopOpacity="0.55" />
            <stop offset="100%" stopColor="var(--core)" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="coreGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="var(--core)" stopOpacity="0.45" />
            <stop offset="60%" stopColor="var(--core)" stopOpacity="0.12" />
            <stop offset="100%" stopColor="var(--core)" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="glass" cx="38%" cy="32%" r="70%">
            <stop offset="0%" stopColor={pal.glassStop} stopOpacity={pal.glassOpacity} />
            <stop offset="30%" stopColor={pal.glassStop} stopOpacity="0.08" />
            <stop offset="100%" stopColor={pal.glassStop} stopOpacity="0" />
          </radialGradient>
          <linearGradient id="metal" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor={pal.metal[0]} />
            <stop offset="30%" stopColor={pal.metal[1]} />
            <stop offset="55%" stopColor={pal.metal[2]} />
            <stop offset="100%" stopColor={pal.metal[3]} />
          </linearGradient>
          <linearGradient id="metal2" x1="1" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={pal.metal2[0]} />
            <stop offset="50%" stopColor={pal.metal2[1]} />
            <stop offset="100%" stopColor={pal.metal2[2]} />
          </linearGradient>
          <linearGradient id="copper" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor={pal.copper[0]} />
            <stop offset="35%" stopColor={pal.copper[1]} />
            <stop offset="55%" stopColor={pal.copper[2]} />
            <stop offset="100%" stopColor={pal.copper[3]} />
          </linearGradient>
          <radialGradient id="sweep" cx="50%" cy="0%" r="100%">
            <stop offset="0%" stopColor={pal.sparkWhite} stopOpacity="0.88" />
            <stop offset="100%" stopColor="var(--core)" stopOpacity="0" />
          </radialGradient>
          <pattern id="hex" width="8" height="13.856" patternUnits="userSpaceOnUse" patternTransform="translate(200 200)">
            <path d="M4 0 L8 2.309 L8 6.928 L4 9.237 L0 6.928 L0 2.309 Z M4 9.237 V13.856" fill="none" stroke="var(--core)" strokeWidth="0.45" />
          </pattern>
          <clipPath id="hub">
            <circle cx="200" cy="200" r="76" />
          </clipPath>
        </defs>

        <circle cx="200" cy="200" r="228" fill="url(#halo)" />

        {/* bevelled metal housing, notches, bezel glow rings, screws, struts */}
        <circle cx="200" cy="200" r="182" fill="none" stroke="url(#metal)" strokeWidth="20" />
        <circle cx="200" cy="200" r="191.5" fill="none" stroke={pal.outerRim} strokeWidth="0.8" opacity="0.6" />
        <circle cx="200" cy="200" r="172.5" fill="none" stroke={pal.innerRim} strokeWidth="1.2" opacity="0.7" />
        <g stroke={pal.tick} opacity="0.28">
          {range(120).map((i) => (
            <line key={i} x1="200" x2="200" y1="20" y2={i % 10 === 0 ? 27 : 23} strokeWidth="0.6" transform={`rotate(${i * 3} 200 200)`} />
          ))}
        </g>
        {range(24).map((i) => (
          <rect key={i} x="198" y="29" width="4" height="8" rx="1" fill={pal.notchFill} stroke={pal.notchStroke} strokeWidth="0.5" transform={`rotate(${i * 15 + 7.5} 200 200)`} />
        ))}
        <g fill="none" stroke="var(--core)">
          <circle cx="200" cy="200" r="195" strokeWidth="3.5" opacity="0.16" />
          <circle cx="200" cy="200" r="195" strokeWidth="1.2" opacity="0.65" />
          <circle cx="200" cy="200" r="169" strokeWidth="1" opacity="0.45" />
        </g>
        {range(12).map((i) => (
          <g key={i} transform={`rotate(${i * 30 + 15} 200 200)`}>
            <circle cx="200" cy="15.5" r="3.6" fill="url(#metal2)" stroke={pal.screwStroke} strokeWidth="0.6" />
            <path d="M197.6 15.5 H202.4 M200 13.1 V17.9" stroke={pal.screwCross} strokeWidth="0.9" transform={`rotate(${i * 17} 200 15.5)`} />
          </g>
        ))}

        {/* coil bed & struts */}
        <circle cx="200" cy="200" r="166" fill="none" stroke={pal.bedOuter} strokeWidth="1.5" />
        <circle cx="200" cy="200" r="135" fill="none" stroke={pal.bedFill} strokeWidth="62" opacity="0.8" />
        <g stroke={pal.bedInner} strokeWidth="0.8">
          {range(40).map((i) => (
            <line key={i} x1="200" x2="200" y1="36" y2="96" transform={`rotate(${i * 9 + 4.5} 200 200)`} />
          ))}
        </g>
        {range(COILS).map((i) => (
          <g key={i} transform={`rotate(${(i * 360) / COILS + 18} 200 200)`}>
            <path d="M193 40 L207 40 L204 100 L196 100 Z" fill="url(#metal2)" stroke={pal.strutStroke} strokeWidth="0.6" />
            <circle cx="200" cy="50" r="2" fill={pal.strutCenter} stroke={pal.outerRim} strokeWidth="0.6" />
            <circle cx="200" cy="90" r="1.6" fill={pal.strutCenter} stroke={pal.outerRim} strokeWidth="0.6" />
            <line x1="200" x2="200" y1="56" y2="84" stroke="var(--core)" strokeWidth="0.8" opacity="0.5" />
          </g>
        ))}
        <circle cx="200" cy="200" r="104" fill={pal.hubFill} stroke={pal.hubStroke} strokeWidth="2" />

        {/* stationary instrument ticks & unlit copper coils */}
        <g>
          {range(TICKS).map((i) => (
            <line
              key={i}
              x1="200"
              x2="200"
              y1={i % 5 === 0 ? 2 : 4}
              y2="9"
              stroke="var(--core)"
              strokeWidth={i % 5 === 0 ? 1.6 : 0.8}
              opacity={i % 5 === 0 ? 0.8 : 0.4}
              transform={`rotate(${(i * 360) / TICKS} 200 200)`}
            />
          ))}
        </g>
        {range(COILS).map((i) => coil(i, false))}

        {/* hub: honeycomb, radiating fins, crisp layered Mark VI cyan glow strokes */}
        <circle cx="200" cy="200" r="76" fill="url(#hex)" clipPath="url(#hub)" opacity="0.22" />
        <g stroke="var(--core)" opacity="0.55">
          {range(48).map((i) => (
            <line key={i} x1="200" x2="200" y1="106" y2={i % 4 === 0 ? 120 : 114} strokeWidth={i % 4 === 0 ? 1.4 : 0.7} transform={`rotate(${i * 7.5} 200 200)`} />
          ))}
        </g>
        <g fill="none">
          <circle cx="200" cy="200" r="98" stroke="var(--core)" strokeWidth="11" opacity="0.14" />
          <circle cx="200" cy="200" r="98" stroke="var(--core)" strokeWidth="5" opacity="0.92" />
          <circle cx="200" cy="200" r="90" stroke={pal.ringLight} strokeWidth="1.2" opacity="0.85" />
          <circle cx="200" cy="200" r="78" stroke="var(--core)" strokeWidth="0.8" opacity="0.6" />
          <polygon points={triangle(74)} stroke="var(--core)" strokeWidth="14" strokeLinejoin="round" opacity="0.16" />
          <polygon points={triangle(74)} stroke="var(--core)" strokeWidth="7" strokeLinejoin="round" fill="color-mix(in srgb, var(--core) 14%, transparent)" />
          <polygon points={triangle(60)} stroke={pal.nodeCore} strokeWidth="1.6" strokeLinejoin="round" opacity="0.9" />
          <polygon points={triangle(48)} stroke="var(--core)" strokeWidth="0.8" strokeLinejoin="round" opacity="0.6" strokeDasharray="3 3" />
        </g>
        {[180, 300, 60].map((deg) => {
          const [x, y] = pt(74, deg).split(" ");
          return (
            <g key={deg}>
              <circle cx={x} cy={y} r="5.5" fill={pal.nodeFill} stroke="var(--core)" strokeWidth="1.4" />
              <circle cx={x} cy={y} r="2" fill={pal.nodeCore} />
            </g>
          );
        })}

        {/* stationary optical lens spokes & glass dome */}
        <g stroke={pal.nodeCore} fill="none" opacity="0.72">
          <circle cx="200" cy="200" r="32" strokeWidth="1.1" />
          <circle cx="200" cy="200" r="36" strokeWidth="0.6" strokeDasharray="2 3" />
          {range(8).map((i) => (
            <line key={i} x1="200" x2="200" y1="168" y2="178" strokeWidth="1" transform={`rotate(${i * 45} 200 200)`} />
          ))}
        </g>
        {range(6).map((i) => (
          <path key={i} d={sector(26, 31, 34, i * 60 + 8)} fill="var(--core)" opacity="0.45" />
        ))}
        <circle cx="200" cy="200" r="100" fill="url(#glass)" opacity="0.35" />
        <path d={arc(150, 300, 70)} fill="none" stroke={pal.glassHighlight} strokeWidth="2" opacity="0.12" strokeLinecap="round" />

        <g ref={waves} />
      </svg>

      {/* Layer 2 (animated): outermost segmented HUD arcs */}
      <svg ref={ringA} className="layer spin" viewBox="-50 -50 500 500">
        <g fill="none" stroke="var(--core)">
          {[0, 95, 140, 230, 300].map((from, i) => (
            <path key={i} d={arc(214, from, [70, 30, 75, 50, 40][i])} strokeWidth={i % 2 ? 1 : 2.2} opacity={i % 2 ? 0.5 : 0.78} />
          ))}
          <circle cx="200" cy="200" r="220" strokeWidth="1" strokeDasharray="1 6" opacity="0.48" />
        </g>
        {[20, 140, 260].map((deg) => (
          <path key={deg} d={`M ${pt(225, deg)} L ${pt(231, deg - 2)} L ${pt(231, deg + 2)} Z`} fill="var(--core)" opacity="0.8" />
        ))}
      </svg>

      {/* Layer 3 (animated): counter-rotating scale ring with numbered graduations */}
      <svg ref={ringB} className="layer spin" viewBox="-50 -50 500 500">
        <g stroke="var(--core)">
          {range(72).map((i) => (
            <line
              key={i}
              x1="200"
              x2="200"
              y1={i % 6 === 0 ? -4 : -1}
              y2="3"
              strokeWidth={i % 6 === 0 ? 1.4 : 0.6}
              opacity={i % 6 === 0 ? 0.78 : 0.35}
              transform={`rotate(${i * 5} 200 200)`}
            />
          ))}
        </g>
        <g fill="var(--core)" opacity="0.6" fontSize="6" fontFamily="ui-monospace, Consolas, monospace" textAnchor="middle">
          {range(12).map((i) => (
            <text key={i} x="200" y="-8" transform={`rotate(${i * 30} 200 200)`}>{String(i * 30).padStart(3, "0")}</text>
          ))}
        </g>
        <path d={arc(206, 200, 110)} fill="none" stroke="var(--core)" strokeWidth="3" opacity="0.35" strokeLinecap="round" />
      </svg>

      {/* Layer 4 (animated): inner racing data arcs + counter-rotating hub ring */}
      <svg ref={ringC} className="layer spin" viewBox="-50 -50 500 500">
        <g fill="none" stroke="var(--core)" strokeLinecap="round">
          {[0, 60, 105, 180, 250, 290].map((from, i) => (
            <path key={i} d={arc(110, from, [40, 25, 55, 45, 20, 50][i])} strokeWidth={i % 3 === 0 ? 2 : 1} opacity={i % 3 === 0 ? 0.85 : 0.55} />
          ))}
        </g>
        <g ref={inner}>
          <circle cx="200" cy="200" r="84" fill="none" stroke={pal.ringLight} strokeWidth="1.6" strokeDasharray="10 4 2 4" opacity="0.58" />
          {[0, 120, 240].map((deg) => (
            <path key={deg} d={sector(80, 88, 18, deg)} fill="var(--core)" opacity="0.62" />
          ))}
        </g>
      </svg>

      {/* Layer 5 (animated): lit coils, chase sweep, thinking scanner/comets, voice bars, ripple, and core */}
      <svg className="layer" viewBox="-50 -50 500 500">
        <g ref={coilsLit} style={{ opacity: 0.3 }}>
          {range(COILS).map((i) => coil(i, true))}
        </g>
        <g ref={chase} style={{ opacity: 0.3 }}>
          <path d={sector(104, 160, 48)} fill="url(#sweep)" opacity="0.65" />
        </g>
        <g ref={scan} style={{ opacity: 0 }}>
          <path d={sector(104, 166, 26)} fill="url(#sweep)" opacity="0.55" />
          <path d={arc(170, 0, 26)} fill="none" stroke={pal.nodeCore} strokeWidth="1.6" strokeLinecap="round" />
        </g>
        <g ref={think} style={{ opacity: 0 }} fill="none" strokeLinecap="round">
          {[0, 120, 240].map((deg, i) => (
            <g key={deg} transform={`rotate(${deg} 200 200)`}>
              <path d={arc(64 + i * 7, 0, 70)} stroke="var(--core)" strokeWidth="3" opacity="0.28" />
              <path d={arc(64 + i * 7, 40, 30)} stroke="var(--core)" strokeWidth="3" opacity="0.65" />
              <path d={arc(64 + i * 7, 62, 8)} stroke={pal.sparkWhite} strokeWidth="3.4" />
            </g>
          ))}
        </g>
        <g ref={bars} className="bars" style={{ opacity: 0 }}>
          {range(BARS).map((i) => (
            <g key={i} transform={`rotate(${(i * 360) / BARS} 200 200)`}>
              <rect x="198.6" y="-42" width="2.8" height="26" rx="1.4" />
            </g>
          ))}
        </g>
        <g ref={ripple} className="ripple" style={{ opacity: 0 }}>
          <circle cx="200" cy="200" r="203" fill="none" strokeWidth="2.4" opacity="0.85" />
          <circle cx="200" cy="200" r="108" fill="none" strokeWidth="1.5" opacity="0.8" />
        </g>
        <g ref={core}>
          <circle cx="200" cy="200" r="56" fill="url(#coreGlow)" opacity="0.85" />
          <circle cx="200" cy="200" r="38" fill="url(#hot)" opacity="0.92" />
          <circle cx="200" cy="200" r="20" fill="url(#hot)" />
          <circle cx="200" cy="200" r="8.5" fill={pal.coreDot} />
        </g>
      </svg>
    </div>
  );
});

export default Reactor;
