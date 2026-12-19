"""Procedural game-style story scene renderer for Blender.
Renders one original 3D scene image per narration scene. FFmpeg adds gentle camera motion.
"""
import bpy, sys, json, math, os, random
from mathutils import Vector


def args_after_dashes():
    return sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []


def clear_scene():
    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete(use_global=False)
    for datablocks in (bpy.data.meshes, bpy.data.curves, bpy.data.materials, bpy.data.cameras, bpy.data.lights):
        pass


def mat(name, color, rough=0.82, metallic=0.0):
    m = bpy.data.materials.new(name)
    m.diffuse_color = (*color, 1)
    m.use_nodes = True
    bs = m.node_tree.nodes.get('Principled BSDF')
    bs.inputs['Base Color'].default_value = (*color, 1)
    bs.inputs['Roughness'].default_value = rough
    bs.inputs['Metallic'].default_value = metallic
    return m


def cube(name, loc, scale, material, bevel=0.0):
    bpy.ops.mesh.primitive_cube_add(size=1, location=loc)
    o = bpy.context.object; o.name = name; o.dimensions = scale
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    if material: o.data.materials.append(material)
    if bevel:
        mod=o.modifiers.new('Soft edges','BEVEL'); mod.width=bevel; mod.segments=2
        o.modifiers.new('Weighted normals','WEIGHTED_NORMAL')
    return o


def sphere(name, loc, scale, material):
    bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8, location=loc)
    o=bpy.context.object; o.name=name; o.scale=scale
    if material: o.data.materials.append(material)
    bpy.ops.object.shade_smooth(); return o


def limb(name, a, b, radius, material):
    mid=(Vector(a)+Vector(b))/2; vec=Vector(b)-Vector(a)
    bpy.ops.mesh.primitive_cylinder_add(vertices=12, radius=radius, depth=vec.length, location=mid)
    o=bpy.context.object; o.name=name; o.rotation_mode='QUATERNION'; o.rotation_quaternion=vec.to_track_quat('Z','Y')
    if material: o.data.materials.append(material)
    bevel=o.modifiers.new('Rounded joints','BEVEL'); bevel.width=radius*.35; bevel.segments=2
    o.modifiers.new('Normals','WEIGHTED_NORMAL'); return o


def character(name, x, style, skin, clothes, hair, pose='stand', facing=0):
    # Characters are assembled from original primitive geometry, not imported game assets.
    before=set(bpy.data.objects)
    z=0.0
    if style == 'roblox':
        body=cube(name+'_torso',(x,0,1.25),(.78,.42,.9),clothes,.06)
        head=cube(name+'_head',(x,-.015,2.0),(.62,.58,.62),skin,.07)
        cube(name+'_hair',(x,.0,2.31),(.66,.60,.18),hair,.04)
        # simple face
        for ex in (-.14,.14): sphere(name+'_eye',(x+ex,-.315,2.08),(.045,.025,.055),mat('Ink',(.025,.025,.03)))
        sphere(name+'_mouth',(x,-.326,1.91),(.07,.02,.018),mat('Mouth',(.18,.035,.04)))
        hip=1.0; shoulder=1.58
        leg_r=.13; arm_r=.105
    else:
        sphere(name+'_torso',(x,0,1.3),(.39,.25,.53),clothes)
        sphere(name+'_head',(x,0,2.02),(.31,.29,.36),skin)
        sphere(name+'_hair',(x,.02,2.27),(.33,.30,.17),hair)
        for ex in (-.12,.12): sphere(name+'_eye',(x+ex,-.276,2.07),(.035,.018,.045),mat('Ink',(.02,.02,.03)))
        sphere(name+'_mouth',(x,-.286,1.92),(.055,.018,.014),mat('Mouth',(.2,.035,.04)))
        hip=1.0; shoulder=1.57; leg_r=.115; arm_r=.085
    # Legs: action poses vary by scene.
    if pose in ('run','walk'):
        limb(name+'_legL',(x-.17,0,hip),(x-.32,-.02,.12),leg_r,clothes)
        limb(name+'_legR',(x+.17,0,hip),(x+.34,.06,.22),leg_r,clothes)
    else:
        limb(name+'_legL',(x-.17,0,hip),(x-.19,0,.12),leg_r,clothes)
        limb(name+'_legR',(x+.17,0,hip),(x+.19,0,.12),leg_r,clothes)
    if pose in ('scared','surprised'):
        limb(name+'_armL',(x-.35,0,shoulder),(x-.60,-.03,1.92),arm_r,skin)
        limb(name+'_armR',(x+.35,0,shoulder),(x+.60,-.03,1.92),arm_r,skin)
    elif pose in ('point','accuse'):
        limb(name+'_armL',(x-.35,0,shoulder),(x-.55,0,1.2),arm_r,skin)
        limb(name+'_armR',(x+.35,0,shoulder),(x+.85,-.08,1.68),arm_r,skin)
    elif pose in ('run','walk'):
        limb(name+'_armL',(x-.35,0,shoulder),(x-.62,0,1.42),arm_r,skin)
        limb(name+'_armR',(x+.35,0,shoulder),(x+.62,0,1.72),arm_r,skin)
    else:
        limb(name+'_armL',(x-.35,0,shoulder),(x-.52,0,1.05),arm_r,skin)
        limb(name+'_armR',(x+.35,0,shoulder),(x+.52,0,1.05),arm_r,skin)
    # Parent the character parts to one animated root, preserving their world transforms.
    bpy.ops.object.empty_add(type='PLAIN_AXES', location=(0,0,0))
    root=bpy.context.object; root.name=name+'_animated_root'
    created=[o for o in bpy.data.objects if o not in before and o != root]
    for obj in created:
        world=obj.matrix_world.copy(); obj.parent=root; obj.matrix_world=world
    # A short looping action: walk/run movement or a restrained reaction sway.
    root.location=(0,0,0); root.rotation_euler=(0,0,0); root.keyframe_insert(data_path='location',frame=1); root.keyframe_insert(data_path='rotation_euler',frame=1)
    if pose in ('run','walk'):
        root.location=(0.38 if name=='Lead' else -0.18,0,0.05); root.rotation_euler[1]=math.radians(-3 if name=='Lead' else 2)
    elif pose=='scared':
        root.location=(0,0,0.03); root.rotation_euler[1]=math.radians(4)
    else:
        root.location=(0.04,0,0.025); root.rotation_euler[2]=math.radians(2 if name=='Lead' else -2)
    root.keyframe_insert(data_path='location',frame=12); root.keyframe_insert(data_path='rotation_euler',frame=12)
    root.location=(0,0,0); root.rotation_euler=(0,0,0)
    root.keyframe_insert(data_path='location',frame=24); root.keyframe_insert(data_path='rotation_euler',frame=24)
    return root


def render_one(scene, idx, style, seed, out):
    clear_scene(); rng=random.Random(seed+idx*97)
    text=(scene.get('text','')+' '+scene.get('keywords','')).lower()
    horror=any(w in text for w in ['dark','night','ghost','shadow','blood','scream','fear','haunted','monster','alone','murder','creepy'])
    romance=any(w in text for w in ['love','kiss','date','heart','couple','romance','wedding','friend'])
    indoor=any(w in text for w in ['house','room','door','school','office','hall','kitchen','bedroom'])
    palette = {
      'floor': (0.055,0.075,0.11) if horror else ((0.18,0.20,0.25) if not romance else (0.22,0.16,0.20)),
      'wall': (0.045,0.055,0.085) if horror else ((0.24,0.28,0.34) if not romance else (0.38,0.22,0.28)),
    }
    floor=mat('Environment floor',palette['floor']); wall=mat('Environment backdrop',palette['wall'])
    profile=random.Random(seed)
    skin1=mat('Character skin A',profile.choice([(.72,.48,.32),(.55,.34,.23),(.86,.66,.48)]))
    skin2=mat('Character skin B',profile.choice([(.42,.27,.19),(.68,.43,.29),(.30,.20,.16)]))
    lead_color=profile.choice([(.10,.28,.62),(.18,.42,.34),(.42,.18,.48),(.52,.25,.12)])
    other_color=profile.choice([(.62,.16,.22),(.22,.38,.58),(.62,.42,.12),(.28,.34,.22)])
    cloth1=mat('Outfit A',(.18,.20,.28) if horror else lead_color)
    cloth2=mat('Outfit B',(.22,.18,.24) if horror else other_color)
    hair1=mat('Hair A',profile.choice([(.07,.045,.035),(.18,.12,.08),(.035,.045,.07)])); hair2=mat('Hair B',profile.choice([(.12,.10,.08),(.035,.035,.04),(.22,.12,.07)]))
    # Ground and simple readable environment geometry.
    cube('Ground',(0,0,-.12),(12,12,.2),floor)
    cube('Back wall',(0,3.2,2.7),(12,.25,5.5),wall)
    # Background structures establish a scene rather than a photo collage.
    if indoor:
        cube('Door frame',(-2.1,2.98,1.45),(1.25,.12,2.9),mat('Door trim',(.12,.10,.10)),.04)
        cube('Door',(-2.1,2.88,1.42),(1.02,.10,2.72),mat('Door wood',(.22,.12,.075)),.03)
        cube('Window',(2.1,3.02,2.2),(1.65,.08,1.45),mat('Window glow',(.16,.27,.42) if horror else (.62,.48,.32)),.02)
    else:
        for j in range(5):
            h=rng.uniform(1.8,4.4); x=-4+j*2
            cube('Distant building',(x,2.9,h/2),(1.45,.35,h),mat('Building '+str(j),(.08,.11,.17) if horror else (.20,.25,.32)),.03)
            for wz in range(1,int(h),2): cube('Lit window',(x,2.69,wz),(.22,.025,.32),mat('Window light',(.8,.55,.22) if not horror else (.42,.35,.20)))
    # Atmospheric key light and camera.
    bpy.ops.object.light_add(type='AREA', location=(0,-4,6)); key=bpy.context.object; key.data.energy=850 if not horror else 500; key.data.shape='DISK'; key.data.size=5
    key.rotation_euler=(math.radians(25),0,0)
    bpy.ops.object.light_add(type='AREA', location=(3,1,4)); fill=bpy.context.object; fill.data.energy=250; fill.data.color=(.35,.55,1.0) if horror else (1.0,.62,.38)
    fill.rotation_euler=(math.radians(35),0,math.radians(25))
    # Pick a broad action from the narration; each scene gets a different staging.
    if any(w in text for w in ['run','chase','escape','follow','walk','leave']): pose='run' if ('run' in text or 'chase' in text or 'escape' in text) else 'walk'
    elif any(w in text for w in ['scream','afraid','scared','fear','terrified','shock','suddenly']): pose='scared'
    elif any(w in text for w in ['point','accuse','blame','said','told','warn']): pose='point'
    else: pose='stand'
    character('Lead',-.85,style,skin1,cloth1,hair1,pose)
    # Secondary character / antagonist / companion is staged opposite the lead.
    if idx % 3 == 1 or any(w in text for w in ['she','he','they','friend','mother','father','man','woman','boy','girl']):
        second_pose='scared' if horror and idx%2 else ('point' if idx%2 else 'stand')
        character('Other',1.0,style,skin2,cloth2,hair2,second_pose)
    # A looming silhouette in horror scenes adds drama without graphic imagery.
    if horror and idx%2==1:
        shade=mat('Silhouette',(.018,.022,.035))
        sphere('Distant shadow',(2.55,1.0,1.65),(.42,.28,.9),shade)
        sphere('Shadow head',(2.55,1.0,2.55),(.36,.30,.36),shade)
    bpy.ops.object.camera_add(location=(0,-10,3.1)); cam=bpy.context.object
    target=Vector((0,0,1.35)); direction=target- cam.location
    cam.rotation_euler=direction.to_track_quat('-Z','Y').to_euler(); cam.data.lens=48
    bpy.context.scene.camera=cam
    scene_bpy=bpy.context.scene
    # Blender 5.0.1 on GitHub Actions exposes BLENDER_EEVEE, not
    # BLENDER_EEVEE_NEXT. Avoid removed GTAO properties for compatibility.
    scene_bpy.render.engine = 'BLENDER_EEVEE'
    scene_bpy.render.resolution_x = 480
    scene_bpy.render.resolution_y = 854
    scene_bpy.render.resolution_percentage = 100
    scene_bpy.render.image_settings.file_format='PNG'; scene_bpy.render.film_transparent=False
    scene_bpy.render.fps=12; scene_bpy.frame_start=1; scene_bpy.frame_end=24
    scene_bpy.world.color=(.018,.022,.035) if horror else (.10,.12,.16)
    scene_bpy.view_settings.view_transform='Standard'; scene_bpy.view_settings.look='Medium High Contrast'; scene_bpy.view_settings.exposure=0; scene_bpy.view_settings.gamma=1
    os.makedirs(out,exist_ok=True)
    out_abs = os.path.abspath(out)

    # Remove stale frames so FFmpeg can never mistake files from an earlier run
    # for output from this scene.
    for filename in os.listdir(out_abs):
        if filename.startswith('frame_') and filename.endswith('.png'):
            try:
                os.remove(os.path.join(out_abs, filename))
            except OSError:
                pass

    # Render 8 samples across the full animation for a much faster cloud run.
    # Numbering starts at 1 to match main.py's FFmpeg input pattern.
    scene_bpy.render.use_file_extension = True
    total_frames = 8
    source_frames = [
        round(
            scene_bpy.frame_start +
            i * (scene_bpy.frame_end - scene_bpy.frame_start) /
            (total_frames - 1)
        )
        for i in range(total_frames)
    ]
    for output_index, source_frame in enumerate(source_frames, start=1):
        scene_bpy.frame_set(source_frame)
        frame_path = os.path.join(out_abs, f'frame_{output_index:04d}.png')
        scene_bpy.render.filepath = frame_path
        print(
            f'Scene {idx + 1}: rendering frame {output_index}/{total_frames}',
            flush=True
        )
        bpy.ops.render.render(write_still=True)
        if not os.path.isfile(frame_path) or os.path.getsize(frame_path) == 0:
            raise RuntimeError(f'Blender did not create the expected frame: {frame_path}')
    print(f'Completed scene {idx + 1}: {total_frames} frames', flush=True)


def main():
    a=args_after_dashes()
    if len(a)<4: raise SystemExit('usage: blender -b --python game_renderer.py -- scenes.json style seed outdir')
    src,style,seed,outdir=a[0],a[1],int(a[2]),a[3]
    os.makedirs(outdir,exist_ok=True)
    scenes=json.load(open(src,encoding='utf-8'))
    for i,sc in enumerate(scenes):
        dest=os.path.join(outdir,'scene_%02d'%i)
        render_one(sc,i,style,seed,dest)
        print('Rendered animated scene',dest,flush=True)

if __name__=='__main__': main()
