import {
  buildHTMLStyles,
  buildSVGAttrs,
  isAnimationControls,
  isControllingVariants,
  isSVGTag,
  isVariantLabel,
  isVariantNode,
  renderHTML,
  renderSVG,
  resolveVariantFromProps,
  type FeatureBundle,
  type MotionNodeOptions,
  type ResolvedValues,
  type SVGRenderState,
  type VariantLabels,
  type VisualElementOptions,
} from 'framer-motion';

/** An `m.*` element's props, as framer-motion passes them to its renderer. */
type ElementProps = MotionNodeOptions & { style?: Record<string, unknown> };

/**
 * Stands in for framer-motion's renderer when its feature chunk fails to
 * load (see `createFeatureLoader` in `@/lib/motion-loader`).
 *
 * An `m.*` element computes its style once, from `initial`, and only a
 * renderer moves it afterwards. This one writes the element's `animate`
 * target straight to the DOM when it mounts and on every update, so content
 * shows, and follows prop changes such as a progress bar's `scaleX`, without
 * animating and without remounting anything. It loads no features: gestures
 * do nothing, exits finish at once, and an element driven by
 * `useAnimation()` controls keeps its current style.
 */
class StaticVisualElement {
  // Read by framer-motion's `useVisualElement`. A type other than `html` or
  // `svg` keeps it from attaching a layout projection node.
  readonly type = 'static';
  readonly projection = undefined;
  readonly animationState = undefined;
  manuallyAnimateOnMount = false;
  enteringChildren: unknown = undefined;

  private instance: HTMLElement | SVGElement | null = null;
  private props: ElementProps;
  private readonly latestValues: ResolvedValues;
  private readonly children = new Set<StaticVisualElement>();
  private readonly parent: StaticVisualElement | undefined;
  private readonly isSVG: boolean;

  constructor(
    private readonly component: unknown,
    options: VisualElementOptions<HTMLElement | SVGElement>
  ) {
    this.props = options.props;
    this.latestValues = { ...options.visualState.latestValues };
    this.parent =
      options.parent instanceof StaticVisualElement ? options.parent : undefined;
    this.isSVG = options.isSVG === true;
  }

  getProps(): ElementProps {
    return this.props;
  }

  mount(instance: HTMLElement | SVGElement): void {
    this.instance = instance;
    this.parent?.children.add(this);
    this.render();
  }

  unmount(): void {
    this.parent?.children.delete(this);
    this.instance = null;
  }

  update(props: ElementProps): void {
    this.props = props;
    this.render();
  }

  updateFeatures(): void {}

  scheduleRenderMicrotask(): void {}

  /** Whether this element takes its `animate` label from its parent. */
  private inheritsVariants(): boolean {
    return (
      isVariantNode(this.props) &&
      !isControllingVariants(this.props) &&
      this.props.inherit !== false
    );
  }

  /** The `animate` label this element passes down, as framer-motion does. */
  private treeAnimate(): VariantLabels | undefined {
    if (isControllingVariants(this.props)) {
      return isVariantLabel(this.props.animate) ? this.props.animate : undefined;
    }
    return this.props.inherit !== false
      ? this.parent?.treeAnimate()
      : undefined;
  }

  private render(): void {
    if (!this.instance) return;
    let animate = this.props.animate;
    if (animate === undefined && this.inheritsVariants()) {
      animate = this.parent?.treeAnimate();
    }
    if (
      animate !== undefined &&
      typeof animate !== 'boolean' &&
      !isAnimationControls(animate)
    ) {
      const definitions = Array.isArray(animate) ? animate : [animate];
      for (const definition of definitions) {
        const resolved = resolveVariantFromProps(this.props, definition);
        if (!resolved) continue;
        const { transition: _transition, transitionEnd, ...target } = resolved;
        for (const [key, value] of Object.entries(target)) {
          // A keyframe list settles on its last frame.
          const settled = Array.isArray(value) ? value[value.length - 1] : value;
          if (settled !== null && settled !== undefined) {
            this.latestValues[key] = settled;
          }
        }
        Object.assign(this.latestValues, transitionEnd);
      }
    }

    const state: SVGRenderState = {
      style: {},
      transform: {},
      transformOrigin: {},
      vars: {},
      attrs: {},
    };
    if (this.isSVG) {
      buildSVGAttrs(
        state,
        this.latestValues,
        isSVGTag(this.component),
        this.props.transformTemplate,
        this.props.style
      );
      renderSVG(this.instance as SVGElement, state);
    } else {
      buildHTMLStyles(state, this.latestValues, this.props.transformTemplate);
      renderHTML(this.instance as HTMLElement, state);
    }

    for (const child of this.children) {
      if (child.inheritsVariants()) child.render();
    }
  }
}

/** Renders every `m.*` element at its `animate` state, with no animation. */
export const staticFeatures: FeatureBundle = {
  // framer-motion calls only the members StaticVisualElement defines.
  renderer: (component, options) =>
    new StaticVisualElement(component, options) as never,
};
