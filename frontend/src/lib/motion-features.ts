// Loaded lazily by `loadMotionFeatures` in src/lib/motion-loader.ts, which the
// app-wide <LazyMotion> in app/providers.tsx uses, so the animation features
// stay out of the first-load chunk.
import { domAnimation } from 'framer-motion';

export default domAnimation;
