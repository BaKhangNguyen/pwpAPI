"""Dual-boundary, color-independent tape tracker for the DSE Mars Rover.

Drop-in replacement for lane_detection.py. Compatible with camera.py:
    detector = LaneDetector()
    processed_image = detector.process(frame)

Green contours show ALL qualifying tape boundaries, even disconnected strips.
Cyan paths are calculated from local paired tape coordinates in either direction.
No single long straight line is fitted: a curved lane creates a curved path.

This program requires cv2 and numpy only. No fixed tape-color setting.
"""
import cv2
import numpy as np

# Imaging and detection settings. These can be tuned using raw webcam frames.
FLOOR_TOP = 0.00           # No fixed top crop; floor appearance filters objects.
MIN_COLOR_SAT = 38        # Minimum saturation for colored tape, any hue.
MIN_COLOR_DISTANCE = 16  # Minimum Lab color difference relative to the floor.
DARK_CONTRAST = 32        # Used when no colored tape can be established.
LIGHT_CONTRAST = 35
MIN_COMPONENT_AREA = 12   # Keep short / distant tape fragments.
MIN_COMPONENT_SPAN = 12
MAX_STRIP_HALF_WIDTH = 15 # Reject thick dark objects rather than tape.
GAP_CLOSE_LENGTH = 15     # Close very short breaks without drawing across floor.
BORDER_COLOR = (0, 245, 30)    # Green, in OpenCV BGR order.
BORDER_WIDTH = 2
CENTER_COLOR = (255, 255, 0)   # Cyan, visible between blue/dark borders.
CENTER_WIDTH = 4
DRAW_CENTER = True
SAVE_DEBUG_MASK = False

_K3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
_K9_V = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 9))
_K9_H = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 3))


def _floor_region(height, width):
    mask = np.zeros((height, width), np.uint8)
    ytop = int(height * FLOOR_TOP)
    # The lower part is the floor; allow the far corners of the T.
    polygon = np.array([[(0, height-1), (width-1, height-1),
                         (int(.99*width), ytop),
                         (int(.01*width), ytop)]], dtype=np.int32)
    cv2.fillPoly(mask, polygon, 255)
    return mask


def _relative_appearance(frame):
    """Compare each pixel with the main floor appearance, not one tape color."""
    h, w = frame.shape[:2]
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    # Center-lower floor patch, robust to thin strips crossing it.
    patch = lab[int(h*.34):h:3, ::3]
    floor = np.median(patch.reshape(-1,3), axis=0).astype(np.int16)
    lab_s = lab.astype(np.int16)
    a = lab_s[:,:,1] - floor[1]
    b = lab_s[:,:,2] - floor[2]
    chroma = np.sqrt(a.astype(np.float32)**2 + b.astype(np.float32)**2)
    darkness = floor[0] - lab_s[:,:,0]
    lightness = lab_s[:,:,0] - floor[0]
    floor_mask = _floor_region(h,w)
    return hsv, chroma, darkness, lightness, floor_mask


def _parts(mask):
    n, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, 8)
    return labels, [(i, stats[i], centroids[i]) for i in range(1,n)]


def _eligible_parts(mask, floor_mask, min_area=MIN_COMPONENT_AREA, floorlike=None):
    """Keep thin and elongated tape shapes; reject blobs and tiny dots."""
    h,w = mask.shape
    labels, parts = _parts(mask)
    good = []
    for idx, stats, center in parts:
        x,y,bw,bh,area = map(int,stats)
        if area < min_area or max(bw,bh) < MIN_COMPONENT_SPAN:
            continue
        if area > h*w*.075:
            continue
        # A tile grid crosses most of the image in BOTH directions.
        # A T-junction may be wide, but occupies only a limited height.
        if bw > w*.90 and bh > h*.90 and area < 0.025*bw*bh:
            continue
        sub = ((labels[y:y+bh,x:x+bw] == idx).astype(np.uint8)*255)
        thick = cv2.distanceTransform(cv2.copyMakeBorder(
            sub,1,1,1,1,cv2.BORDER_CONSTANT,value=0), cv2.DIST_L2,3)
        if thick.max() > MAX_STRIP_HALF_WIDTH:
            continue
        fill = area / max(1,bw*bh)
        # A sharply turning strip or T junction can occupy much of its
        # bounding box. Thickness above already rejects solid objects.
        # Include distant tape; previous code incorrectly forced every
        # candidate to touch the bottom 39% of the image.
        if y+bh <= h*FLOOR_TOP:
            continue
        # Tape lies ON the floor. Shoes and furniture are usually bordered
        # by other objects, not by the dominant floor-colored pixels.
        if floorlike is not None:
            x0,y0=max(0,x-8),max(0,y-8)
            x1,y1=min(w,x+bw+8),min(h,y+bh+8)
            local=(labels[y0:y1,x0:x1]==idx).astype(np.uint8)
            ring=cv2.dilate(local,cv2.getStructuringElement(
                cv2.MORPH_ELLIPSE,(13,13))) > 0
            ring &= (local==0)
            ring &= (floor_mask[y0:y1,x0:x1]>0)
            floor_fraction = float(np.mean(floorlike[y0:y1,x0:x1][ring])) if np.any(ring) else 0.0
            if floor_fraction < (.72 if y+bh < h*.27 else .57):
                continue
        good.append((idx,(x,y,bw,bh,area),center))
    return labels,good


def _mask_for_ids(labels, parts, selected_ids):
    accepted = np.zeros(labels.shape, np.uint8)
    for idx, (x,y,bw,bh,area), _ in parts:
        if idx in selected_ids:
            crop = accepted[y:y+bh,x:x+bw]
            crop[labels[y:y+bh,x:x+bw] == idx] = 255
    return accepted


def _angle_diff(hues, target):
    """Hue is circular, with 0 and 179 both red."""
    diff = np.abs(hues.astype(np.int16) - int(target))
    return np.minimum(diff, 180-diff)


def _color_tape(hsv, chroma, floor_mask, darkness):
    """Detect multiple separate pieces of the SAME tape hue, not just one."""
    h,w = floor_mask.shape
    hue = hsv[:,:,0]
    sat = hsv[:,:,1]
    raw = ((sat >= MIN_COLOR_SAT) & (chroma >= MIN_COLOR_DISTANCE)
           & (floor_mask > 0)).astype(np.uint8)*255
    # A minimal close connects broken pixels without turning the whole floor
    # into a connected object. Bigger gap bridging occurs after color selection.
    raw = cv2.morphologyEx(raw, cv2.MORPH_CLOSE, _K3)
    floorlike = ((np.abs(darkness)<43) & (chroma<22))
    labels,parts = _eligible_parts(raw,floor_mask,floorlike=floorlike)
    if not parts:
        return np.zeros_like(raw), 0

    # Identify likely tape colors using STRIP-SHAPED pieces close to the rover.
    anchors=[]
    anchor_ids=set()
    for idx,(x,y,bw,bh,area),center in parts:
        sy = labels[y:y+bh,x:x+bw]==idx
        if y+bh >= h*.60 and area >= 22 and max(bw,bh)>=30:
            local_hues=hue[y:y+bh,x:x+bw][sy]
            if len(local_hues):
                anchors.append((area, int(np.median(local_hues))))
                anchor_ids.add(idx)
    # If only far tape is visible, use the longest colored strip as an anchor.
    if not anchors:
        largest=sorted(parts,key=lambda item:max(item[1][2],item[1][3]),reverse=True)
        for idx,(x,y,bw,bh,area),center in largest[:2]:
            if area>=30 and max(bw,bh)>=36:
                hh=hue[y:y+bh,x:x+bw][labels[y:y+bh,x:x+bw]==idx]
                if len(hh):
                    anchors.append((area,int(np.median(hh))))
                    anchor_ids.add(idx)
    if not anchors:
        return np.zeros_like(raw), 0

    # Separate similar-hue tape from red/yellow floor markers in the distance.
    # Multiple near-rover colors are allowed, so both boundaries may differ.
    # Pool similar observed hues. A small unrelated colored object should
    # not establish its own track color just because it is close to the rover.
    groups=[]
    for area,hh in sorted(anchors,reverse=True):
        for group in groups:
            if min(abs(hh-group[0]),180-abs(hh-group[0]))<=16:
                group[1]+=area
                break
        else:
            groups.append([hh,area])
    groups.sort(key=lambda group:group[1],reverse=True)
    main_hues=[hh for hh,area in groups if area>=max(22,groups[0][1]*.30)][:3]
    selected=set()
    for idx,(x,y,bw,bh,area),center in parts:
        local=labels[y:y+bh,x:x+bw]==idx
        local_hue=hue[y:y+bh,x:x+bw][local]
        if local_hue.size == 0:
            continue
        # Some blurred distant tape may lose saturation. Allow the similar
        # hue to remain eligible with a small margin.
        if any(np.mean(_angle_diff(local_hue,hh)<=20) >= .47 for hh in main_hues):
            selected.add(idx)
    strong = _mask_for_ids(labels,parts,selected)
    # Improve continuity of all accepted tape pieces. The weak mask must
    # match an actual observed tape hue, so tile grout is not included.
    matching = np.zeros_like(raw)
    for hh in main_hues:
        matching |= (((_angle_diff(hue,hh)<=19) & (sat>=max(29,MIN_COLOR_SAT-10))
                      & (chroma>=max(12,MIN_COLOR_DISTANCE-4))
                      & (floor_mask>0)).astype(np.uint8)*255)
    # Do not accept unrelated distant objects: weak pixels need to be
    # near a verified segment or form their own elongated component.
    grown = cv2.bitwise_and(matching,cv2.dilate(strong,_K9_V,iterations=2))
    grown |= cv2.bitwise_and(matching,cv2.dilate(strong,_K9_H,iterations=2))
    combined = strong | grown
    # Bridge horizontal and vertical short ripped gaps without drawing a
    # straight line across the entire image.
    vertical = cv2.morphologyEx(combined,cv2.MORPH_CLOSE,
                                 cv2.getStructuringElement(cv2.MORPH_RECT,(3,GAP_CLOSE_LENGTH)))
    horizontal = cv2.morphologyEx(combined,cv2.MORPH_CLOSE,
                                   cv2.getStructuringElement(cv2.MORPH_RECT,(GAP_CLOSE_LENGTH,3)))
    result = cv2.bitwise_or(vertical,horizontal)
    # Only let bridges survive around actual colored tape.
    support=cv2.dilate(combined,cv2.getStructuringElement(cv2.MORPH_RECT,(17,17)))
    result=cv2.bitwise_and(result,support)
    result=cv2.morphologyEx(result,cv2.MORPH_CLOSE,_K3)
    return result,len(selected)


def _neutral_tape(darkness, lightness, floor_mask, previous=None):
    """Black/white tape detection, testing strong thresholds before weaker ones.

    The first valid high-contrast strips are accepted. Grout is weaker and a
    full-screen tile grid is rejected as a grid rather than a path.
    """
    h,w=floor_mask.shape
    for strength,thresholds in ((darkness,(125,105,85,65)),
                                (lightness,(110,90,70,50))):
        for threshold in thresholds:
            raw=((strength>=threshold)&(floor_mask>0)).astype(np.uint8)*255
            raw=cv2.morphologyEx(raw,cv2.MORPH_CLOSE,_K3)
            labels,parts=_eligible_parts(raw,floor_mask,min_area=20,
                                        floorlike=(np.abs(darkness)<38))
            accepted=[]
            for idx,(x,y,bw,bh,area),center in parts:
                if max(bw,bh)<32:continue
                # Near-floor grout is usually a one-pixel seam. Do not
                # promote it to an achromatic tape anchor.
                sub=(labels[y:y+bh,x:x+bw]==idx).astype(np.uint8)
                dist=cv2.distanceTransform(cv2.copyMakeBorder(sub,1,1,1,1,cv2.BORDER_CONSTANT,value=0),cv2.DIST_L2,3)
                if y+bh>h*.60 and dist.max()<1.7:continue
                # At least one substantial tape-like section must begin near
                # the rover (or have direct support from recent tape).
                if y+bh>h*.60 or (previous is not None and np.any(
                    (labels[y:y+bh,x:x+bw]==idx)&
                    (cv2.dilate(previous[y:y+bh,x:x+bw],_K9_V)>0))):
                    accepted.append(idx)
            if not accepted:
                continue
            # After a tape contrast class has been established, include other
            # separate qualifying strips at the SAME threshold, including
            # the far end of the T. Do not require near connectivity.
            selected=set()
            for idx,(x,y,bw,bh,area),_ in parts:
                if max(bw,bh)<22 or area<20:continue
                sub=(labels[y:y+bh,x:x+bw]==idx).astype(np.uint8)
                dist=cv2.distanceTransform(cv2.copyMakeBorder(sub,1,1,1,1,cv2.BORDER_CONSTANT,value=0),cv2.DIST_L2,3)
                if dist.max()<1.25:continue
                selected.add(idx)
            return _mask_for_ids(labels,parts,selected)
    return np.zeros_like(floor_mask)


def _remove_tiny(mask):
    # Accepted tape has already passed shape filtering. A second thickness
    # test would throw away sharp L corners and the other lane border.
    labels,parts=_parts(mask)
    selected={idx for idx, stats, center in parts
              if int(stats[4])>=12 and max(int(stats[2]),int(stats[3]))>=12}
    return _mask_for_ids(labels,parts,selected)


def _centerline(mask, rail_points=None, max_width_fraction=1.7):
    """Track two rails from a persistent pair of observations.

    Use local x(y) slopes in both directions. Never use the horizontal T bar
    as a rail. One missing rail may be estimated using the other and the
    observed lane-width trend. The line ends when current evidence runs out.
    """
    h,w=mask.shape
    step=max(2,round(h/100))
    min_sep=max(15,w*.065)
    max_sep=w*max_width_fraction
    samples={}
    for y in sorted(set(range(int(h*FLOOR_TOP)+2,h,step))|{h-1}):
        band=mask[max(0,y-1):min(h,y+2)]
        active=(band>0).sum(axis=0)>=min(2,len(band))
        d=np.diff(np.r_[False,active,False].astype(np.int8))
        runs=[]
        for a,b in zip(np.flatnonzero(d==1),np.flatnonzero(d==-1)):
            width=b-a
            if 1<=width<=max(32,w*.15):
                runs.append((float(a+b-1)/2,int(width)))
        samples[y]=runs
    rows=sorted(samples)
    # A true rail should continue across nearby rows. Short isolated objects
    # are poor seeds even when they are close to the camera.
    def support(y,x):
        score=0
        for yy in (y-4*step,y-2*step,y+2*step,y+4*step):
            if yy not in samples:continue
            if any(abs(xx-x)<=abs(yy-y)*3.2+5 for xx,_ in samples[yy]):score+=1
        return score
    seeds=[]
    for y in rows:
        if y<h*.06:continue
        runs=samples[y]
        for i,(l,lw) in enumerate(runs):
            for r,rw in runs[i+1:]:
                width=r-l
                if not min_sep<=width<=min(w*.99,max_sep):continue
                ls,rs=support(y,l),support(y,r)
                if min(ls,rs)<2:continue
                if max(lw,rw)>max(6,min(lw,rw)*4):continue
                # Favor persistent nearby strips around the viewing center.
                score=(ls+rs)*2 + (y/h)*8 + width/w*5 - abs((l+r)/2-w/2)/w*7
                seeds.append((score,y,l,r))
    if not seeds:return []
    # Try several different seeds if one is interrupted by a T bar or object.
    seeds.sort(reverse=True)
    chosen=[]
    for s in seeds:
        if all(abs(s[1]-t[1])>h*.09 or abs(s[2]-t[2])+abs(s[3]-t[3])>w*.13 for t in chosen):
            chosen.append(s)
        if len(chosen)>=4:break

    def slope(hist):
        tail=hist[-12:]
        if len(tail)<2:return 0.
        # Median pair slopes over several rows resists torn-edge jitter.
        # Estimate the local slope over a wider baseline to reduce pixel noise.
        n=max(1,len(tail)//3)
        ya=sum(v[0] for v in tail[:n])/n; xa=sum(v[1] for v in tail[:n])/n
        yb=sum(v[0] for v in tail[-n:])/n; xb=sum(v[1] for v in tail[-n:])/n
        value=(xb-xa)/(yb-ya) if yb!=ya else 0.
        return max(-3.8,min(3.8,value))

    def walk(seed,direction):
        _,sy,l,r=seed
        lh=[(sy,l)];rh=[(sy,r)]; widths=[(sy,r-l)]
        path=[(sy,l,r,2)]
        scan=[y for y in rows if (y-sy)*direction>0]
        if direction<0:scan.reverse()
        last_evidence=sy
        last_pair=sy
        for y in scan:
            sl,sr=slope(lh),slope(rh)
            el=lh[-1][1]+sl*(y-lh[-1][0]);er=rh[-1][1]+sr*(y-rh[-1][0])
            # Estimate width from observed paired rows; no fixed lane width.
            sw=slope(widths)
            expected_width=max(min_sep,min(max_sep,widths[-1][1]+sw*(y-widths[-1][0])))
            # If a rail is missing, the observed width trend provides a
            # second prediction that follows bends with the surviving rail.
            if abs(y-lh[-1][0])>step*2:el=er-expected_width
            if abs(y-rh[-1][0])>step*2:er=el+expected_width
            runs=samples[y]
            # Widen search on turns or gaps, but constrain jumps.
            tl=min(w*.12,max(12,step*(2.0+abs(sl)),abs(y-lh[-1][0])*1.1+8))
            tr=min(w*.12,max(12,step*(2.0+abs(sr)),abs(y-rh[-1][0])*1.1+8))
            lc=[(abs(x-el),i,x) for i,(x,_) in enumerate(runs) if abs(x-el)<=tl]
            rc=[(abs(x-er),i,x) for i,(x,_) in enumerate(runs) if abs(x-er)<=tr]
            pairs=[]
            for dl,i,x in lc:
                for dr,j,z in rc:
                    if i==j or not min_sep<=z-x<=max_sep:continue
                    if abs((z-x)-expected_width)>max(w*.095,expected_width*.36):continue
                    pairs.append((dl+dr+abs(z-x-expected_width)*.45,x,z))
            a=b=None
            if pairs:
                _,a,b=min(pairs)
            elif lc or rc:
                # Do not assign the same visible strip to both sides.
                options=[(d,0,x) for d,i,x in lc]+[(d,1,x) for d,i,x in rc]
                _,side,x=min(options)
                if side==0:a=x
                else:b=x
            if a is None and b is None:
                # Both rails can leave opposite edges as perspective widens.
                # Require two measured outward slopes and edge contact.
                # Clipped runs flatten their measured slope at the image edge.
                # Estimate from earlier, unclipped observations instead.
                lu=[v for v in lh if v[1]>w*.015][-12:]
                ru=[v for v in rh if v[1]<w*.985][-12:]
                sl_edge=slope(lu);sr_edge=slope(ru)
                left_edge = lh[-1][1] < w*.08 and sl_edge*direction < -.10
                right_edge = rh[-1][1] > w*.92 and sr_edge*direction > .10
                el=lh[-1][1]+sl_edge*(y-lh[-1][0])
                er=rh[-1][1]+sr_edge*(y-rh[-1][0])
                if (left_edge and right_edge and el < w*.04 and er > w*.96
                        and len(widths)>=5 and abs(y-last_pair)<=h*.80
                        and 0 <= (el+er)/2 < w):
                    path.append((y,el,er,0))
                    continue
                if abs(y-last_evidence)>h*.12:break
                continue
            last_evidence=y
            if a is not None and b is not None:
                lh.append((y,a));rh.append((y,b));widths.append((y,b-a));last_pair=y
                path.append((y,a,b,2));continue
            # Continue only with a currently visible rail. At image edges
            # a rail can legitimately be outside the view for the full length.
            if a is None:
                rh.append((y,b))
                estimate=b-expected_width
                exit_ok=(estimate<max(12,w*.055) and lh[-1][1]<w*.14 and sl*direction<.1)
                if abs(y-lh[-1][0])>h*.24 and not exit_ok:break
                a=estimate
            else:
                lh.append((y,a))
                estimate=a+expected_width
                exit_ok=(estimate>w-max(12,w*.055) and rh[-1][1]>w*.86 and sr*direction>-.1)
                if abs(y-rh[-1][0])>h*.24 and not exit_ok:break
                b=estimate
            if min_sep<=b-a<=max_sep and -w*.1<=(a+b)/2<=w*1.1:
                path.append((y,a,b,1))
        return path

    best=[];best_score=-1
    for seed in chosen:
        path=walk(seed,-1)[::-1][:-1]+walk(seed,1)
        real=sum(p[3]==2 for p in path)
        if real<max(5,int(h*.045/step)):continue
        # Prefer long, well-supported tracks over a short false pair.
        score=real*2+len(path)*.7+seed[0]*.5
        if score>best_score:best_score=score;best=path
    if not best:return []
    # A common low-camera view: both rails disappear through the lower
    # left/right image edges. Infer their continuation from measured rail
    # slopes, not from a fixed lane width or center-screen assumption.
    measured=np.asarray([(y,a,b) for y,a,b,c in best if c==2],dtype=float)
    if len(measured)>=6:
        for direction in (1,-1):
            ordered=measured if direction==1 else measured[::-1]
            end_y,left,right=ordered[-1]
            if left>w*.09 or right<w*.91:continue
            tail=ordered[-max(7,int(len(ordered)*.65)):]
            la=tail[tail[:,1]>w*.018];ra=tail[tail[:,2]<w*.982]
            if len(la)<3 or len(ra)<3:continue
            lm,lb=np.polyfit(la[:,0],la[:,1],1)
            rm,rb=np.polyfit(ra[:,0],ra[:,2],1)
            if lm*direction>=-.08 or rm*direction<=.08:continue
            if np.percentile(abs(la[:,1]-(lm*la[:,0]+lb)),80)>w*.035:continue
            if np.percentile(abs(ra[:,2]-(rm*ra[:,0]+rb)),80)>w*.035:continue
            start=best[-1][0] if direction==1 else best[0][0]
            limit=h-1 if direction==1 else 0
            extension=[]
            for yy in range(int(start)+direction,int(limit)+direction,direction):
                l=lm*yy+lb;r=rm*yy+rb
                if not (l<w*.10 and r>w*.90 and 0<=(l+r)/2<w):break
                extension.append((yy,l,r,0))
            if direction==1:best.extend(extension)
            else:best=extension[::-1]+best
    if rail_points is not None:
        rail_points.extend((y,a,b) for y,a,b,confidence in best if confidence==2)
    ys=np.array([p[0] for p in best],dtype=float)
    xs=np.array([(p[1]+p[2])/2 for p in best],dtype=float)
    # Interpolate short missing rows. Median then triangular smoothing
    # removes spikes while preserving local slope and curved geometry.
    dense_y=np.arange(int(ys[0]),int(ys[-1])+1,dtype=np.int32)
    dense_x=np.interp(dense_y,ys,xs)
    k=max(4,round(h*.025));padded=np.pad(dense_x,(k,k),mode='edge')
    dense_x=np.median(np.array([padded[i:i+2*k+1] for i in range(len(dense_x))]),axis=1)
    weights=np.r_[np.arange(1,k+2),np.arange(k,0,-1)].astype(float);weights/=weights.sum()
    dense_x=np.convolve(np.pad(dense_x,(k,k),mode='edge'),weights,mode='valid')
    # If the midpoint samples already describe a nearly straight line,
    # remove remaining small kinks without straightening a genuinely curved lane.
    if len(dense_y)>12:
        coef=np.polyfit(dense_y,dense_x,1)
        fitted=np.polyval(coef,dense_y)
        if np.percentile(np.abs(dense_x-fitted),90)<max(3,w*.022):
            dense_x=fitted
    good=measured[(measured[:,1]>w*.025)&(measured[:,2]<w*.975)]
    if len(good)>=8 and np.ptp(good[:,0])>=h*.13:
        midpoint=(good[:,1]+good[:,2])*.5
        coef=np.polyfit(good[:,0],midpoint,1)
        residual=np.abs(midpoint-np.polyval(coef,good[:,0]))
        # Use one line only if BOTH observed rail shapes are nearly linear.
        # A genuine curve must keep its local midpoint geometry.
        lr=np.abs(good[:,1]-np.polyval(np.polyfit(good[:,0],good[:,1],1),good[:,0]))
        rr=np.abs(good[:,2]-np.polyval(np.polyfit(good[:,0],good[:,2],1),good[:,0]))
        if max(np.percentile(residual,90),np.percentile(lr,90),np.percentile(rr,90))<max(2,w*.009):
            proposed=np.polyval(coef,dense_y)
            if np.percentile(np.abs(proposed-dense_x),90)<w*.075:
                dense_x=proposed
    return [(int(y),int(round(x))) for y,x in zip(dense_y,dense_x) if 0<=x<w]



def _direction_mask(mask, horizontal):
    """Keep locally direction-consistent tape, not crossing marks.

    Small line-shaped kernels preserve gently curved and diagonal strips.
    Work on a one-pixel dilation so distant narrow tape survives.
    """
    size=23 if horizontal else 15
    radius=(size-3)//2
    mid=size//2
    grown=cv2.dilate(mask,_K3)
    result=np.zeros_like(mask)
    base=0 if horizontal else 90
    for angle in range(base-30,base+31,15) if horizontal else range(base-45,base+46,15):
        kernel=np.zeros((size,size),np.uint8)
        a=np.deg2rad(angle); dx=int(round(radius*np.cos(a)));dy=int(round(radius*np.sin(a)))
        cv2.line(kernel,(mid-dx,mid-dy),(mid+dx,mid+dy),1,1)
        result |= cv2.morphologyEx(grown,cv2.MORPH_OPEN,kernel)
    return cv2.bitwise_and(mask,result)


def _center_paths(mask):
    """Find pairs along either scan axis; no track layout or fixed hue."""
    h,w=mask.shape
    vp=[]; raw_pairs=[]
    vertical=_centerline(_direction_mask(mask,False),vp)
    raw_vertical=_centerline(mask,raw_pairs)
    if len(raw_pairs)>=max(5,len(vp)*.85) and len(raw_vertical)>len(vertical)*1.12:
        vertical,vp=raw_vertical,raw_pairs
    paths=[]
    if len(vertical)>=8 and len(vp)>=5:
        path=np.array([(x,y) for y,x in vertical],np.int32)
        paths.append((path,vp,False))
    # Detect transverse corridors independently. A large gap between
    # distant crossbars is not evidence of a sideways corridor.
    hm=_direction_mask(mask,True)
    candidates=[]
    regions=[(0,w)]
    if paths:
        near_x=int(paths[0][0][0,0])
        if w*.15<near_x<w*.85:
            regions.extend([(0,near_x),(near_x,w)])
    for x0,x1 in regions:
        hp=[]
        horizontal=_centerline(np.ascontiguousarray(hm[:,x0:x1].T),hp,.67)
        if len(horizontal)<8 or len(hp)<5:continue
        q=np.asarray(hp,dtype=float)
        # A rail turning away may still present a few horizontal pixels.
        # Keep the consistent-width section, not those isolated end pixels.
        widths=q[:,2]-q[:,1];typical=float(np.median(widths))
        q=q[abs(widths-typical)<=max(12,typical*.32)]
        if len(q)<5:continue
        groups=np.split(q,np.flatnonzero(np.diff(q[:,0])>max(16,w*.07))+1)
        q=max(groups,key=lambda g:len(g))
        if len(q)<5:continue
        hp=[tuple(v) for v in q]
        span=q[-1,0]-q[0,0]
        width=float(np.median(q[:,2]-q[:,1]))
        if span<max(18,w*.07) or width>span*1.45:continue
        if np.max(np.diff(q[:,0]))>max(18,w*.085):continue
        n=max(2,len(q)//4)
        a=q[:n].mean(axis=0);b=q[-n:].mean(axis=0)
        slopes=(b[1:]-a[1:])/max(1,b[0]-a[0])
        if max(abs(slopes))>.85 or abs(slopes[0]-slopes[1])>.65:continue
        # Compute midpoints directly from observed transverse rail pairs.
        # A short gap is interpolated, but no unsupported horizontal tail.
        yy=np.arange(int(q[0,0]),int(q[-1,0])+1)
        xx=np.interp(yy,q[:,0],(q[:,1]+q[:,2])*.5)
        k=4;xx=np.convolve(np.pad(xx,(k,k),mode='edge'),np.ones(2*k+1)/(2*k+1),mode='valid')
        path=np.column_stack((yy+x0,np.rint(xx))).astype(np.int32)
        # A horizontal path through the middle of a long confirmed
        # vertical corridor is generally a pair of crossbars, not a turn.
        if paths:
            v=paths[0][0]
            dist=np.sqrt(np.sum((path[::4,None,:].astype(float)-v[None,::4,:])**2,axis=2))
            if np.mean(np.min(dist,axis=1)<max(5,w*.022))>.65:continue
            i,j=np.unravel_index(np.argmin(dist),dist.shape)
            if dist[i,j]<max(6,w*.025) and .16<j/max(1,dist.shape[1]-1)<.84:
                continue
        candidates.append((path,[(y+x0,a,b) for y,a,b in hp],True))
    # Keep the strongest candidate in each distinct horizontal section.
    for candidate in sorted(candidates,key=lambda item:len(item[1]),reverse=True):
        a=candidate[0]
        duplicate=False
        for b,_,t in paths:
            if not t:continue
            dist=np.sqrt(np.sum((a[::4,None,:].astype(float)-b[None,::4,:])**2,axis=2))
            if max(np.mean(np.min(dist,axis=1)<max(5,w*.025)),np.mean(np.min(dist,axis=0)<max(5,w*.025)))>.55:
                duplicate=True;break
        if not duplicate:paths.append(candidate)
    # Join a supported perpendicular corridor to an adjacent main-path
    # endpoint. Never join through detected tape or across long empty gaps.
    if len(paths)>1 and not paths[0][2]:
        vertical_path=paths[0][0]
        for k in range(1,len(paths)):
            hp,pairs,t=paths[k]
            if not t:continue
            best=None
            for vi in (0,-1):
                for hi in (0,-1):
                    ve=vertical_path[vi].astype(float);he=hp[hi].astype(float)
                    vn=vertical_path[min(18,len(vertical_path)-1) if vi==0 else max(0,len(vertical_path)-19)].astype(float)
                    hn=hp[min(18,len(hp)-1) if hi==0 else max(0,len(hp)-19)].astype(float)
                    vd=ve-vn;hd=he-hn
                    mat=np.column_stack((vd,-hd))
                    if abs(np.linalg.det(mat))<1e-5:continue
                    a,b=np.linalg.solve(mat,he-ve)
                    if a<-.4 or b<-.4:continue
                    point=ve+a*vd
                    dv=np.linalg.norm(point-ve);dh=np.linalg.norm(point-he)
                    if max(dv,dh)>w*.19 or dv+dh>w*.30:continue
                    if not (0<=point[0]<w and 0<=point[1]<h):continue
                    # Only bridge the free interior of a detected corridor.
                    clear=True
                    for end in (ve,he):
                        pts=np.rint(np.linspace(end,point,max(3,int(np.linalg.norm(end-point))))).astype(int)
                        if np.mean(mask[pts[:,1],pts[:,0]]>0)>.05:clear=False
                    if clear and (best is None or dv+dh<best[0]):best=(dv+dh,vi,hi,point)
            if best is not None:
                _,vi,hi,point=best;pt=np.rint(point).astype(np.int32)[None,:]
                vertical_path=np.vstack((pt,vertical_path)) if vi==0 else np.vstack((vertical_path,pt))
                hp=np.vstack((pt,hp)) if hi==0 else np.vstack((hp,pt))
                paths[0]=(vertical_path,paths[0][1],False)
                paths[k]=(hp,pairs,True)
    return paths

def _reject_interior_marks(mask, rail_points):
    """Reject small disconnected marks well inside a confirmed two-rail lane.

    Keep full-size rail segments and crossbars, including T-junctions. This
    deliberately favors the main lane over isolated markings within it.
    """
    if len(rail_points)<8:return mask
    ys=np.array([p[0] for p in rail_points],dtype=float)
    ls=np.array([p[1] for p in rail_points],dtype=float)
    rs=np.array([p[2] for p in rail_points],dtype=float)
    h,w=mask.shape
    labels,parts=_parts(mask)
    result=mask.copy()
    for idx,stats,center in parts:
        x,y,bw,bh,area=map(int,stats)
        if max(bw,bh)>h*.18 or bw>bh*1.6:continue
        if y<ys[0] or y+bh-1>ys[-1]:continue
        # Only reject when a confirmed pair was actually observed nearby.
        cy=float(center[1])
        if np.min(abs(ys-cy))>h*.045:continue
        left=float(np.interp(cy,ys,ls));right=float(np.interp(cy,ys,rs))
        margin=(right-left)*.18
        if x>left+margin and x+bw-1<right-margin:
            crop=result[y:y+bh,x:x+bw]
            crop[labels[y:y+bh,x:x+bw]==idx]=0
    return result


class LaneDetector:
    """Mark all tape strips independently and the middle of two lane rails."""
    def __init__(self):
        self.last_detection={"left":False,"right":False,
                             "center":False,"tape":False}
        self.previous_mask=None
        self.frame_number=0
        self.previous_centers={}

    def process(self,frame):
        if frame is None or frame.size==0: return frame
        self.frame_number+=1
        output=frame.copy()
        hsv,chroma,darkness,lightness,floor=_relative_appearance(frame)
        colored,ncolor=_color_tape(hsv,chroma,floor,darkness)
        if cv2.countNonZero(colored)>=24:
            mask=colored
        else:
            mask=_neutral_tape(darkness,lightness,floor,self.previous_mask)
        mask=_remove_tiny(mask)
        if cv2.countNonZero(mask)<24:
            self.previous_mask=None
            self.previous_centers={}
            self.last_detection={"left":False,"right":False,
                                 "center":False,"tape":False}
            return output

        paths=_center_paths(mask) if DRAW_CENTER else []
        rail_points=next((pairs for _,pairs,t in paths if not t),[])
        mask=_reject_interior_marks(mask,rail_points)

        # Draw EVERY separate confirmed tape contour. No winner-takes-all
        # connected-component restriction. This restores left rail and far T.
        contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        shown=0
        for c in contours:
            if cv2.arcLength(c,True)<20 or cv2.contourArea(c)<4:
                continue
            cv2.drawContours(output,[c],-1,BORDER_COLOR,BORDER_WIDTH,
                             lineType=cv2.LINE_AA)
            shown+=1
        if not shown:
            self.previous_mask=None
            self.previous_centers={}
            self.last_detection={"left":False,"right":False,
                                 "center":False,"tape":False}
            return frame.copy()

        # Draw both valid orientations. Only smooth where the present
        # path agrees with the previous frame; don't keep a stale overlay.
        current={}
        for path, pairs, transposed in paths:
            key=(bool(transposed), int(np.mean(path[:,0])>=mask.shape[1]/2) if transposed else 0)
            axis=0 if transposed else 1
            other=1-axis
            previous=self.previous_centers.get(key,{}) if isinstance(self.previous_centers,dict) else {}
            for point in path:
                old=previous.get(int(point[axis]))
                if old is not None and abs(old-point[other])<6:
                    point[other]=round(.8*point[other]+.2*old)
            current[key]={int(p[axis]):int(p[other]) for p in path}
            cv2.polylines(output,[path],False,CENTER_COLOR,CENTER_WIDTH,lineType=cv2.LINE_AA)
        self.previous_centers=current
        self.previous_mask=mask
        h,w=mask.shape
        lower=mask[int(.47*h):]
        has_left=cv2.countNonZero(lower[:,:int(w*.45)])>=25
        has_right=cv2.countNonZero(lower[:,int(w*.55):])>=25
        self.last_detection={"left":has_left,"right":has_right,
                             "center":bool(paths),"tape":shown>0}
        if SAVE_DEBUG_MASK and self.frame_number%60==0:
            cv2.imwrite('tape_debug_mask.png',mask)
        return output


def frame_processor(image):
    return LaneDetector().process(image)
