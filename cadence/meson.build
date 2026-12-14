conf = configuration_data()
conf.set('PYTHON', py_installation.full_path())
conf.set('VERSION', meson.project_version())
conf.set('APP_ID', app_id)
conf.set('pkgdatadir', pkgdatadir)
conf.set('localedir', localedir)

configure_file(
  input: 'cadence.in',
  output: 'cadence',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x',
)

install_subdir(
  '.',
  install_dir: py_installation.get_install_dir() / 'cadence',
  exclude_directories: ['__pycache__'],
  exclude_files: ['meson.build', 'cadence.in'],
)
