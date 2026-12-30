on ctl(cmd)
	return do shell script "/bin/bash \"$HOME/Library/Application Support/FaceChecker/ctl.sh\" " & cmd
end ctl

on launch_app()
	try
		ctl("start")
	on error msg
		tell me to activate
		display alert msg
	end try
end launch_app

on run
	launch_app()
end run

on reopen
	launch_app()
end reopen

on idle
	if ctl("status") is not "running" then tell me to quit
	return 3
end idle

on quit
	try
		ctl("stop")
	end try
	continue quit
end quit
