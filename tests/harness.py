"""Stub out bpy so the addon module can be imported & tested outside Blender."""
import sys
import types

REPO = __file__.rsplit('tests', 1)[0].rstrip('\\/')


def _mod(name):
    m = types.ModuleType(name)
    sys.modules[name] = m
    return m


class _Any:
    def __init__(self, *a, **k):
        pass

    def __call__(self, *a, **k):
        return _Any()


def install():
    if 'bpy' in sys.modules:
        return sys.modules['bpy']

    bpy = _mod('bpy')
    props = _mod('bpy.props')
    for attr in ('StringProperty', 'IntProperty', 'BoolProperty', 'FloatProperty',
                 'EnumProperty', 'PointerProperty', 'CollectionProperty',
                 'FloatVectorProperty', 'IntVectorProperty'):
        setattr(props, attr, _Any)
    bpy.props = props

    btypes = _mod('bpy.types')
    for attr in ('Operator', 'Panel', 'UIList', 'PropertyGroup', 'Menu',
                 'AddonPreferences', 'Header', 'AssetMetaData'):
        setattr(btypes, attr, type(attr, (_Any,), {}))
    bpy.types = btypes

    previews = _mod('bpy.utils.previews')
    previews.new = lambda *a, **k: types.SimpleNamespace(
        load=lambda *a, **k: types.SimpleNamespace(icon_id=0))
    previews.remove = lambda *a, **k: None
    utils = _mod('bpy.utils')
    utils.previews = previews
    bpy.utils = utils

    bpy.data = types.SimpleNamespace(
        images={}, collections={}, materials={}, objects={},
        armatures={}, meshes={}, actions={}, node_groups={},
    )
    bpy.context = types.SimpleNamespace(
        scene=None, active_object=None, selected_objects=[],
        window_manager=types.SimpleNamespace(progress_begin=lambda *a: None,
                                             progress_update=lambda *a: None,
                                             progress_end=lambda: None),
        preferences=types.SimpleNamespace(addons={}),
    )
    bpy.ops = types.SimpleNamespace()
    bpy.app = types.SimpleNamespace(version=(4, 2, 0))

    bmesh = _mod('bmesh')
    bmesh.new = lambda *a, **k: None

    io_utils = _mod('bpy_extras.io_utils')
    io_utils.ImportHelper = type('ImportHelper', (_Any,), {})
    bpy_extras = _mod('bpy_extras')
    bpy_extras.io_utils = io_utils
    return bpy


def load_addon():
    install()
    sys.path.insert(0, REPO)
    import io_import_3dmigoto as addon
    return addon
