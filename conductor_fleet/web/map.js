// A small orthographic scene made of physical parts in a single world space.
// Every point is projected once. Devices are laid out by role, never by load.
const svg = (name, attrs, body = "") => `<${name} ${attrs}>${body}</${name}>`;
const pair = ([x,y,z=0]) => [+(x-y).toFixed(2), +((x+y)*.48-z).toFixed(2)];
const points = p => p.map(x => pair(x).join(",")).join(" ");
const edge = (p, ink, width=1.2, extra="") =>
  svg("polyline", `points="${points(p)}" fill="none" stroke="${ink}" stroke-width="${width}" stroke-linecap="round" stroke-linejoin="round" ${extra}`);
const face = (p, fill, ink = "none", width = .7) =>
  svg("polygon", `points="${points(p)}" fill="${fill}" stroke="${ink}" stroke-width="${width}" stroke-linejoin="round"`);
const group = (transform, content, attrs="") => svg("g", `transform="${transform}" ${attrs}`,content);
const repeat = (count, fn) => Array.from({length:count},(_,i)=>fn(i)).join("");
const circle = (x,y,z,r,c) => {
  const [cx,cy]=pair([x,y,z]);
  return svg("ellipse", `cx="${cx}" cy="${cy}" rx="${r}" ry="${r*.48}" fill="${c}"`);
};
const steel = ["#c4d7e5","#8ca6b8","#557287","#d0e6f2"];
const slate = ["#496678","#2a4352","#152a37","#67849a"];
const coal = ["#223b4a","#142b37","#0d202d","#426275"];
const cool = ["#6eb5ca","#397485","#204b61","#b8eff5"];
const shadow = ["#162f3c","#0c1c27","#0e222f","#244355"];
const lamp = c => [c,c,c,c];
const plane = (x,y,a,b,z) => [[x,y,z],[x+a,y,z],[x+a,y+b,z],[x,y+b,z]];
function block(x,y,w,d,z,h,palette=steel) {
  const [a,b,c,d1]=plane(x,y,w,d,z);
  const [e,f,g,h1]=plane(x,y,w,d,z+h);
  return face([h1,g,c,d1],palette[1])+face([g,f,b,c],palette[2])
    +face([e,f,g,h1],palette[0],palette[3])+edge([h1,g,f],palette[3],.9);
}
const center = (w,d,z,h,p) => block(-w/2,-d/2,w,d,z,h,p);
const vent = (x,y,z,n,gap=2.5,len=5) => repeat(n,i=>edge([[x+gap*i,y,z],[x+gap*i,y,z-len]],"#0a1b24",1.3));
const foot = (tint,selected) => {
  const p=plane(-44,-44,88,88,-6), rim = selected ? tint : "#476176";
  return face(plane(-48,-43,96,96,-13),"#07131c88")
    +center(88,88,-9,6,shadow)
    +face(p,"#16303e",rim,selected?2:1)
    +face(plane(-37,-37,74,74,-5),"#102734","#254756")
    +repeat(4,i=>{
      const [x,y,z]=p[i];
      return edge([[x*.78,y,z],[x,y,z],[x,y*.78,z]],rim,1.5);
    });
};
const bolts = (x,y,w,d,z) => plane(x,y,w,d,z).map(([a,b])=>
  circle(a,b,z,2,"#688599")+circle(a+.3,b-.3,z+.5,1,"#152e3b")).join("");
function mini(c){
  return center(48,48,-4,4,coal)+center(64,64,0,21,steel)
    +edge([[-32,32,3],[32,32,3],[32,-32,3]],"#354a5e",1.1)
    +repeat(2,i=>edge([[-23+11*i,32.2,12],[-17+11*i,32.2,12]],"#122833",3.6))
    +vent(-1,32.3,14,5,2.2,4)
    +edge([[21,32.2,12],[23,32.2,12]],c,3)
    +edge([[32,-24,9],[32,23,9]],"#293d4a",2)
    +circle(0,0,21.4,10,"#7594a8")+circle(0,0,22,6,"#aac3d3");
}
function laptop(c){
  const keys=repeat(5,row=>repeat(12,col=>face(plane(-33+col*5.6,-18+row*5.25,4.6,4.1,4),"#314858")));
  const panel=face([[-40,-23,4],[40,-23,4],[40,-29,59],[-40,-29,59]],"#122631","#a3bbca",2.6)
    +edge([[-40,-29,59],[40,-29,59],[40,-23,4]],"#e0edf4",1.3)
    +face([[-36,-23.7,9],[36,-23.7,9],[36,-28.5,54],[-36,-28.5,54]],"#173c4a")
    +face([[-36,-23.7,9],[-21,-23.7,9],[-21,-28.5,54],[-36,-28.5,54]],"#275469")
    +repeat(8,i=>{
      const v=49-4.6*i, t=-23.4-(v-6)*.107, start= -16 + (i%3)*3;
      return edge([[start,t,v],[start+[24,33,12,15,25,35,29,9][i],t,v]], [c,"#8bacbf","#fcbe86","#6494ab"][i%4],1.7)
        +edge([[-33,t,v],[-25+i%3,t,v]],"#7896aa",1.3);
    });
  return block(-41,-24,82,54,-2,5,steel)+keys+face(plane(-13,11,26,14,3.6),"#91abbe","#e2edf4")
    +panel+edge([[41,10,.5],[41,18,.5]],"#19334a",2);
}
function compute(c){
  return center(51,51,-4,4,coal)+center(62,62,0,28,slate)+center(64,64,28,6,cool)
    +repeat(4,j=>edge([[31,-22,6+j*5],[31,22,6+j*5]],"#0b2029",2))
    +vent(-26,31.3,22,13,2.4,14)
    +block(12,31,14,1,9,10,coal)
    +edge([[15,32.3,15],[22,32.3,15]],c,3)
    +center(46,46,34,1,coal)+bolts(-26,-26,52,52,35)
    +repeat(13,i=>edge([[-20+i*3.35,-20,36],[-20+i*3.35,20,36]],i%3?"#7094a8":"#9cbccc",1.6))
    +circle(0,0,37,17,"#112c39")+circle(0,0,38,13,"#244451")
    +circle(0,0,39,6,c);
}
function fan(cx,cy,size){
  return group(`translate(${cx} ${cy}) scale(${size})`,
    svg("circle",'r="12" fill="#091b27" stroke="#456276" stroke-width="1.4"')
    +repeat(7,i=>svg("path",`transform="rotate(${i*360/7})" d="M1 0Q9 1 8 -6Q1 -10 1 0" fill="#527486"`))
    +svg("circle",'r="3" fill="#99bece"'));
}
function tower(c){
  const cabinet = block(-20,-29,40,58,-2,76,slate)
    +block(-20,-29,40,58,74,4,steel)
    +face([[-17,29,2],[17,29,2],[17,29,70],[-17,29,70]],"#142c38")
    +group("matrix(1 .48 0 1 -29 13.92)",fan(0,-20,1.17)+fan(0,-50,1.17))
    +face([[20,24,3],[20,-24,3],[20,-24,68],[20,24,68]],"#142e3c","#486a78")
    +repeat(9,i=>edge([[20,-18+i*4.3,58],[20,-18+i*4.3,17]],"#2e495a",2))
    +edge([[20,-19,10],[20,19,10]],"#5f8196",1.7)
    +edge([[-15,29.4,72],[7,29.4,72]],c,2.1)
    +face(plane(-12,-16,24,21,79),"#456776")+circle(0,-6,79,10,"#273e4d")
    +circle(10,19,79,3,c);
  return cabinet;
}
function nas(c){
  return center(68,38,-4,4,coal)+center(76,43,0,46,slate)+center(76,43,46,3,steel)
    +repeat(5,i=>{
      const x=-34+i*12;
      return block(x,21,10,2,4,38,coal)
        +edge([[x+3,23,38],[x+3,23,11]],"#728c9d",2.4)
        +edge([[x+6,23,38],[x+6,23,16]],"#435f74",1.9)
        +edge([[x+3,23,8],[x+6,23,8]],c,2);
    })
    +repeat(4,i=>edge([[29,21.6,37-5*i],[33,21.6,37-5*i]],i===0?c:"#78a6b8",1.7))
    +repeat(7,i=>edge([[38,14,35-i*4],[38,-14,35-i*4]],"#10212c",1.8))
    +edge([[-29,-13,49.5],[27,-13,49.5]],"#869fad",.9);
}
const shapes={laptop,portable:laptop,mini,compute,tower,nas,computer:compute};
const locations=[
  [458,105],[206,159],[714,159],[118,322],[822,322],[305,425],[635,425]
];
const layouts=[[],[0],[1,2],[0,5,6],[1,2,5,6],[0,3,4,5,6],[0,1,2,3,4,6],[0,1,2,3,4,5,6]];
const compactLocations=[[312,114],[112,229],[512,229],[112,449],[512,449],[182,677],[442,677]];
let hub=[470,278];
const tints={working:"#7aedce",ready:"#8ad6ed",attention:"#ffb87a",offline:"#899baa",held:"#f2ae87"};
function link(node,x,y,index,active){
  const [X,Y]=hub;
  const dx=x-X,dy=y-Y;
  const bend=(dx+dy/.48)/2;
  const elbow=hub[0]===312?[X+dx*.66,Y+dy*.34]:[X+bend,Y+bend*.48];
  const line=`M${X} ${Y} L${elbow.join(" ")} L${x} ${y}`;
  const ink=tints[node.state],broken=node.state==="offline";
  const props=`d="${line}" fill="none" stroke-linejoin="round" stroke-linecap="round"`;
  const color=active||node.state==="working"?ink:broken?"#485668":"#426377";
  return svg("path",`${props} stroke="#091824" stroke-width="7"`)
    +svg("path",`${props} stroke="${color}" stroke-width="${active?2.8:1.8}" ${broken?'stroke-dasharray="5 7"':''}`)
    +svg("circle",`cx="${elbow[0]}" cy="${elbow[1]}" r="3.2" fill="#0e202d" stroke="${color}" stroke-width="1.6"`)
    +(node.state==="working"?svg("path",`${props} pathLength="100" stroke="${ink}" stroke-width="4"
      stroke-dasharray="6 94" class="signal ${node.collecting?"return":""}" style="animation-delay:-${index*.33}s"`):"");
}
function grid(width,height){
  return svg("defs","",
    svg("pattern",'id="iso" width="82" height="39.36" patternUnits="userSpaceOnUse"',
      svg("path",'d="M0 0 82 39.36 M0 39.36 82 0" fill="none" stroke="#2a4657" stroke-width=".75"')
      +svg("circle",'cx="41" cy="19.68" r="1.3" fill="#416176"'))
    +svg("radialGradient",'id="fade"',svg("stop",'offset="0" stop-color="#fff"')
      +svg("stop",'offset=".74" stop-color="#ddd"')+svg("stop",'offset="1" stop-color="#555"'))
    +svg("mask",'id="cut"',svg("rect",`width="${width}" height="${height}" fill="url(#fade)"`)))
    +svg("rect",`width="${width}" height="${height}" fill="url(#iso)" mask="url(#cut)" opacity=".62"`);
}
function centerNode(active){
  const c=active?tints.working:"#82c3d0";
  return group(`translate(${hub.join(" ")})`,center(46,46,-5,9,coal)+center(43,43,4,4,cool)
    +center(37,37,8,7,slate)+center(31,31,15,2,coal)
    +face(plane(-11,-11,22,22,17),c)
    +center(13,13,17,5,slate)+center(9,9,22,3,lamp(c)));
}
export function paint(nodes,selected,drawing,labels,escape){
  const slots=layouts[nodes.length]||[];
  const compact=matchMedia("(max-width:690px)").matches;
  const [width,height]=compact?[624,824]:[940,535];
  hub=compact?[312,380]:[470,278];
  drawing.setAttribute("viewBox",`0 0 ${width} ${height}`);
  let devices="", buttons="";
  const traces=["","",""];
  nodes.forEach((n,i)=>{
    const [x,y]=(compact?compactLocations:locations)[slots[i]], chosen=selected===n.name;
    const ink=tints[n.state],body=shapes[n.kind]||compute;
    traces[chosen?2:n.state==="working"?1:0]+=link(n,x,y,i,chosen);
    devices+=group(`translate(${x} ${y})`,foot(ink,chosen)+body(ink),
      n.state==="offline"?'opacity=".5"':"");
    buttons+=`<button type="button" data-node="${escape(n.name)}" class="node ${n.state}"
      style="left:${100*x/width}%;top:${100*(y+41)/height}%" aria-pressed="${chosen}">
      <span><i class="dot"></i>${escape(n.label)}</span><small>${escape(n.note)}</small></button>`;
  });
  const focus=document.activeElement?.dataset.node;
  drawing.innerHTML=grid(width,height)+traces.join("")+centerNode(nodes.some(n=>n.state==="working"))+devices;
  labels.innerHTML=buttons;
  if(focus) Array.from(labels.children).find(el=>el.dataset.node===focus)?.focus({preventScroll:true});
}
