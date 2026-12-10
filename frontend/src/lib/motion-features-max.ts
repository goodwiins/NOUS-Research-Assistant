// Loaded lazily by `loadMaxMotionFeatures` in src/lib/motion-loader.ts, for
// the components that animate `layout`, so domMax stays out of every chunk
// that imports them.
import { domMax } from 'framer-motion';

export default domMax;
