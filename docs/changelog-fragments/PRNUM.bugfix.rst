Fixed ``Channel.exec_command()`` taking time that grew with the
square of the command output size, which made collecting outputs of
several megabytes slow -- by :user:`ganeshrn`
