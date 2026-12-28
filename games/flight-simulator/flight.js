import * as THREE from 'https://cdn.jsdelivr.net/npm/three@0.180.0/build/three.module.js';
const $=s=>document.querySelector(s);
const sceneEl=$('#scene'),sim=$('#sim');
let renderer,scene,camera,plane,propeller,clock,started=false,engineOn=false,flapsDown=false,braking=false;
let speed=0,altitude=1850,heading=30,pitch=0,roll=0,throttle=0,rudder=0,positionZ=0,verticalSpeed=0;
const keys={};const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
function mat(color,roughness=.8){return new THREE.MeshStandardMaterial({color,roughness});}
function box(parent,w,h,d,x,y,z,material){const m=new THREE.Mesh(new THREE.BoxGeometry(w,h,d),material);m.position.set(x,y,z);parent.add(m);return m;}
function buildWorld(){
 scene=new THREE.Scene();scene.background=new THREE.Color(0x8ab4cc);scene.fog=new THREE.Fog(0x8ab4cc,180,1100);
 camera=new THREE.PerspectiveCamera(66,innerWidth/innerHeight,.1,2200);
 renderer=new THREE.WebGLRenderer({antialias:true,alpha:false,powerPreference:'high-performance'});renderer.setPixelRatio(Math.min(devicePixelRatio,1.6));renderer.setSize(innerWidth,innerHeight);renderer.shadowMap.enabled=true;renderer.shadowMap.type=THREE.PCFSoftShadowMap;sceneEl.appendChild(renderer.domElement);
 scene.add(new THREE.HemisphereLight(0xe6f5ff,0x53664c,2));
 const sun=new THREE.DirectionalLight(0xfff0d4,2.2);sun.position.set(-80,140,-120);sun.castShadow=true;scene.add(sun);
 const ground=new THREE.Mesh(new THREE.PlaneGeometry(1800,1800),mat(0x526d4d));ground.rotation.x=-Math.PI/2;ground.position.y=-2;ground.receiveShadow=true;scene.add(ground);
 const runway=box(scene,32,.3,1100,0,-1.6,-470,mat(0x343d46));runway.receiveShadow=true;
 for(let z=-1000;z<100;z+=70)box(scene,1,.08,34,0,-1.42,z,mat(0xf4f2e7));
 for(const x of [-18,18])box(scene,.45,.3,1100,x,-1.35,-470,mat(0xe6e8df));
 for(let i=0;i<90;i++){const x=(Math.random()-.5)*1000,z=-Math.random()*1200-40;if(Math.abs(x)<40)continue;const trunk=new THREE.Mesh(new THREE.CylinderGeometry(1.2,2,8,5),mat(0x554632));trunk.position.set(x,2,z);scene.add(trunk);const crown=new THREE.Mesh(new THREE.ConeGeometry(7,18,6),mat(0x294d36));crown.position.set(x,14,z);scene.add(crown);}
 // Cessna-like exterior model, assembled from simple geometry for the first prototype.
 plane=new THREE.Group();scene.add(plane);
 const white=mat(0xe7e9e6),red=mat(0xb72f32),glass= new THREE.MeshStandardMaterial({color:0x18384c,metalness:.25,roughness:.18});
 box(plane,2.25,1.15,8,0,0,0,white);
 const nose=new THREE.Mesh(new THREE.ConeGeometry(1.05,2.3,12),white);nose.rotation.x=Math.PI/2;nose.position.z=5;plane.add(nose);
 box(plane,18,.22,2.4,0,.45,0,white);box(plane,5,.18,1.2,0,1.6,-3.1,white);box(plane,.25,2.3,1.2,0,2.1,-3.1,red);
 box(plane,.18,.8,2.4,-.75,.6,2.1,red);box(plane,.18,.8,2.4,.75,.6,2.1,red);
 const prop=new THREE.Group();prop.position.set(0,0,6.05);plane.add(prop);propeller=box(prop,.14,3.4,.12,0,0,0,mat(0x22272c));propeller.rotation.z=.12;prop.userData.spin=true;
 const wheelMat=mat(0x171b20);for(const x of [-1.4,1.4]){const wheel=new THREE.Mesh(new THREE.CylinderGeometry(.48,.48,.25,16),wheelMat);wheel.rotation.z=Math.PI/2;wheel.position.set(x,-1.1,1.5);plane.add(wheel);}
 // Pilot viewpoint and cockpit frame.
 const cockpit=new THREE.Group();camera.position.set(0,2.3,5.2);camera.rotation.set(-.04,0,0);cockpit.add(camera);plane.add(cockpit);
 const dash=box(camera,10,1.1,.45,0,-1.45,-2.7,mat(0x18232b));dash.rotation.x=-.1;
 for(let i=0;i<6;i++){const x=-2.35+(i%3)*2.35,y=-1.25-Math.floor(i/3)*.48;const gauge=new THREE.Mesh(new THREE.CylinderGeometry(.34,.34,.08,32),mat(0x080e13));gauge.rotation.x=Math.PI/2;gauge.position.set(x,y,-2.42);camera.add(gauge);const face=new THREE.Mesh(new THREE.CircleGeometry(.28,32),mat(0xd9e3e8));face.position.set(x,y,-2.365);camera.add(face);for(let n=0;n<9;n++){const a=n/9*Math.PI*2;const tick=box(camera,.025,.035,.012,x+Math.cos(a)*.21,y+Math.sin(a)*.21,-2.345,mat(0x202a31));tick.rotation.z=a;}}
 // windshield pillars and top frame
 for(const x of [-4.4,4.4]){const pillar=box(camera,.12,3.4,.16,x,.1,-3.9,red);pillar.rotation.z=x*.035;}
 const roof=box(camera,9,.12,.2,0,1.55,-3.8,white);
 camera.add(new THREE.AmbientLight(0xffffff,.35));
 plane.position.set(0,1,0);plane.rotation.y=Math.PI;clock=new THREE.Clock();
}
function updateHUD(){ $('#ias').textContent=Math.round(speed);$('#alt').textContent=Math.round(altitude).toLocaleString('pt-BR');$('#rpm').textContent=engineOn?Math.round(700+throttle*23):0;$('#hdg').textContent=String(Math.round((heading+360)%360)).padStart(3,'0'); }
function say(t){$('#message').textContent=t;$('#checkText').textContent=t;}
function step(dt){
 if(!started)return;
 const targetThrottle=throttle;
 if(engineOn){speed+=((targetThrottle*.24)-(speed*.0035)-(braking?.9:0))*dt*10;speed=clamp(speed,0,145);}else speed=Math.max(0,speed-2*dt);
 const airborne=altitude>1852;
 const pitchInput=clamp((keys.ArrowUp?-1:0)+(keys.ArrowDown?1:0)+stickY,-1,1);
 const rollInput=clamp((keys.ArrowLeft?-1:0)+(keys.ArrowRight?1:0)+stickX,-1,1);
 pitch+=(pitchInput*.42-pitch)*Math.min(1,dt*2.5);roll+=(rollInput*.65-roll)*Math.min(1,dt*2.4);
 rudder=clamp(rudder,-1,1);heading+=rudder*speed*.0015*dt*60+roll*speed*.0008*dt*60;
 if(speed>54&&pitchInput<-.12){verticalSpeed+=(Math.abs(pitchInput)*.9)*dt*5;}
 else if(airborne){verticalSpeed+=(pitchInput*.9-verticalSpeed*.25)*dt;}
 else verticalSpeed=0;
 altitude+=verticalSpeed*dt*16;if(altitude<1850){altitude=1850;verticalSpeed=0;}
 positionZ-=speed*.17*dt;
 plane.position.set(0,1+(altitude-1850)*.025,positionZ);plane.rotation.set(pitch,Math.PI+roll*.25,roll*.35);
 camera.position.set(0,2.3+(altitude-1850)*.025,5.2);camera.rotation.set(-.04+pitch*.2,0,roll*.35);
 propeller.rotation.z+=engineOn?(10+throttle*.6)*dt:0;
 updateHUD();
 if(speed>55&&altitude>1852)say('EM VOO · mantenha asas niveladas');
 else if(speed>55)say('VELOCIDADE DE ROTAÇÃO · puxe suavemente');
 else if(speed>20)say('ACELERANDO · mantenha o eixo da pista');
}
let stickX=0,stickY=0;
function animate(){requestAnimationFrame(animate);const dt=Math.min(clock.getDelta(),.04);step(dt);renderer.render(scene,camera);}
function resize(){if(!renderer)return;camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();renderer.setSize(innerWidth,innerHeight);}
function setThrottle(v){throttle=Number(v);$('#throttle').value=throttle;$('#throttleValue').textContent=Math.round(throttle)+'%';}
function bind(){
 $('#startBtn').addEventListener('click',()=>{started=true;sim.classList.add('running');$('#mobileControls').style.display='';say('Cabine pronta · ligue o motor');$('#status').textContent='MOTOR OFF';});
 $('#helpBtn').onclick=()=>$('#helpPanel').hidden=!$('#helpPanel').hidden;$('#closeHelp').onclick=()=>$('#helpPanel').hidden=true;
 $('#throttle').addEventListener('input',e=>setThrottle(e.target.value));
 $('#starter').onclick=()=>{engineOn=true;$('#status').textContent='MOTOR LIGADO';say('Motor ligado · marcha lenta · confira instrumentos');$('#starter').textContent='MOTOR LIGADO';$('#starter').disabled=true;};
 $('#flaps').onclick=()=>{flapsDown=!flapsDown;$('#flaps').textContent='FLAPS '+(flapsDown?'10°':'0°');say(flapsDown?'Flaps 10° selecionados':'Flaps recolhidos');};
 $('#brakes').onpointerdown=()=>{braking=true;$('#brakes').classList.add('active')};$('#brakes').onpointerup=()=>{braking=false;$('#brakes').classList.remove('active')};$('#brakes').onpointerleave=()=>braking=false;
 $('#rudderL').onpointerdown=()=>rudder=-1;$('#rudderL').onpointerup=()=>rudder=0;$('#rudderR').onpointerdown=()=>rudder=1;$('#rudderR').onpointerup=()=>rudder=0;
 const stick=$('#stick');let dragging=false;function moveStick(e){const r=stick.getBoundingClientRect(),x=clamp((e.clientX-(r.left+r.width/2))/(r.width*.34),-1,1),y=clamp((e.clientY-(r.top+r.height/2))/(r.height*.34),-1,1);stickX=x;stickY=y;stick.firstElementChild.style.left=(50+x*34)+'%';stick.firstElementChild.style.top=(50+y*34)+'%';}
 stick.onpointerdown=e=>{dragging=true;stick.setPointerCapture(e.pointerId);moveStick(e)};stick.onpointermove=e=>{if(dragging)moveStick(e)};stick.onpointerup=stick.onpointercancel=()=>{dragging=false;stickX=stickY=0;stick.firstElementChild.style.left='50%';stick.firstElementChild.style.top='50%';};
 window.addEventListener('keydown',e=>{keys[e.key]=true;if(e.key.toLowerCase()==='e'&&!engineOn){engineOn=true;$('#status').textContent='MOTOR LIGADO';$('#starter').textContent='MOTOR LIGADO';$('#starter').disabled=true;say('Motor ligado · marcha lenta');}if(e.key.toLowerCase()==='w')setThrottle(clamp(throttle+4,0,100));if(e.key.toLowerCase()==='s')setThrottle(clamp(throttle-4,0,100));if(e.key.toLowerCase()==='a')rudder=-1;if(e.key.toLowerCase()==='d')rudder=1;if(e.code==='Space'){braking=true;e.preventDefault();}if(e.key.toLowerCase()==='e'&&!engineOn){engineOn=true;$('#status').textContent='MOTOR LIGADO';say('Motor ligado · potência em marcha lenta');}});window.addEventListener('keyup',e=>{keys[e.key]=false;if(e.code==='Space')braking=false;if(['a','d'].includes(e.key.toLowerCase()))rudder=0;});
 
}
function init(){try{buildWorld();bind();animate();window.addEventListener('resize',resize);$('#status').textContent='MOTOR OFF';}catch(e){console.error(e);$('#message').textContent='Falha ao iniciar o cenário 3D. Verifique o suporte a WebGL 2.';}}
init();