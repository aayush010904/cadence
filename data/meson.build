data_conf = configuration_data()
data_conf.set('APP_ID', app_id)

desktop_file = configure_file(
  input: 'io.github.cadence_music.Cadence.desktop.in',
  output: '@0@.desktop'.format(app_id),
  configuration: data_conf,
  install: true,
  install_dir: get_option('datadir') / 'applications',
)

metainfo_file = configure_file(
  input: 'io.github.cadence_music.Cadence.metainfo.xml.in',
  output: '@0@.metainfo.xml'.format(app_id),
  configuration: data_conf,
  install: true,
  install_dir: get_option('datadir') / 'metainfo',
)

install_data(
  'io.github.cadence_music.Cadence.gschema.xml',
  install_dir: get_option('datadir') / 'glib-2.0' / 'schemas',
)

install_data(
  'icons/hicolor/scalable/apps/io.github.cadence_music.Cadence.svg',
  install_dir: get_option('datadir') / 'icons' / 'hicolor' / 'scalable' / 'apps',
)

gnome.compile_schemas(
  build_by_default: true,
  depend_files: files('io.github.cadence_music.Cadence.gschema.xml'),
)

gnome.compile_resources(
  'cadence',
  'cadence.gresource.xml',
  gresource_bundle: true,
  build_by_default: true,
  install: true,
  install_dir: pkgdatadir,
)

desktop_utils = find_program('desktop-file-validate', required: false)
if desktop_utils.found()
  test('Validate desktop file', desktop_utils, args: [desktop_file])
endif

appstreamcli = find_program('appstreamcli', required: false)
if appstreamcli.found()
  test('Validate metainfo file', appstreamcli, args: ['validate', '--no-net', '--explain', metainfo_file])
endif
